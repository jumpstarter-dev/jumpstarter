import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
import yaml
from jumpstarter_protocol import jumpstarter_pb2, jumpstarter_pb2_grpc, kubernetes_pb2
from pydantic import ValidationError

from jumpstarter.client._testing import recording_controller
from jumpstarter.common.exceptions import FileNotFoundError
from jumpstarter.config.client import (
    ClientConfigListV1Alpha1,
    ClientConfigV1Alpha1,
    ClientConfigV1Alpha1Drivers,
    ClientConfigV1Alpha1Lease,
    ShellConfigV1Alpha1,
)
from jumpstarter.config.common import ObjectMeta
from jumpstarter.config.env import JMP_DRIVERS_ALLOW, JMP_ENDPOINT, JMP_NAME, JMP_NAMESPACE, JMP_TOKEN


def test_client_ensure_exists_makes_dir(monkeypatch: pytest.MonkeyPatch):
    with tempfile.TemporaryDirectory() as d:
        monkeypatch.setattr(ClientConfigV1Alpha1, "CLIENT_CONFIGS_PATH", Path(d) / "clients")
        ClientConfigV1Alpha1.ensure_exists()
        assert os.path.exists(ClientConfigV1Alpha1.CLIENT_CONFIGS_PATH)


def test_client_config_try_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(JMP_NAMESPACE, "default")
    monkeypatch.setenv(JMP_NAME, "testclient")
    monkeypatch.setenv(JMP_TOKEN, "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz")
    monkeypatch.setenv(JMP_ENDPOINT, "jumpstarter.my-lab.com:1443")
    monkeypatch.setenv(JMP_DRIVERS_ALLOW, "jumpstarter.drivers.*,vendorpackage.*")

    config = ClientConfigV1Alpha1.try_from_env()
    assert config.alias == "default"
    assert config.metadata.namespace == "default"
    assert config.metadata.name == "testclient"
    assert config.token == "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz"
    assert config.endpoint == "jumpstarter.my-lab.com:1443"
    assert config.drivers.allow == ["jumpstarter.drivers.*", "vendorpackage.*"]
    assert config.drivers.unsafe is False


def test_client_config_try_from_env_not_set():
    config = ClientConfigV1Alpha1.try_from_env()
    assert config is None


def test_client_config_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(JMP_NAMESPACE, "default")
    monkeypatch.setenv(JMP_NAME, "testclient")
    monkeypatch.setenv(JMP_TOKEN, "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz")
    monkeypatch.setenv(JMP_ENDPOINT, "jumpstarter.my-lab.com:1443")
    monkeypatch.setenv(JMP_DRIVERS_ALLOW, "jumpstarter.drivers.*,vendorpackage.*")

    config = ClientConfigV1Alpha1.from_env()
    assert config.alias == "default"
    assert config.metadata.namespace == "default"
    assert config.metadata.name == "testclient"
    assert config.token == "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz"
    assert config.endpoint == "jumpstarter.my-lab.com:1443"
    assert config.drivers.allow == ["jumpstarter.drivers.*", "vendorpackage.*"]
    assert config.drivers.unsafe is False


def test_client_config_from_env_allow_unsafe(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(JMP_NAMESPACE, "default")
    monkeypatch.setenv(JMP_NAME, "testclient")
    monkeypatch.setenv(JMP_TOKEN, "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz")
    monkeypatch.setenv(JMP_ENDPOINT, "jumpstarter.my-lab.com:1443")
    monkeypatch.setenv(JMP_DRIVERS_ALLOW, "UNSAFE")

    config = ClientConfigV1Alpha1.from_env()
    assert config.alias == "default"
    assert config.metadata.namespace == "default"
    assert config.metadata.name == "testclient"
    assert config.token == "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz"
    assert config.endpoint == "jumpstarter.my-lab.com:1443"
    assert config.drivers.unsafe is True


@pytest.mark.parametrize("missing_field", [JMP_NAMESPACE, JMP_NAME])
def test_client_config_from_env_missing_field_raises(monkeypatch: pytest.MonkeyPatch, missing_field):
    monkeypatch.setenv(JMP_NAMESPACE, "default")
    monkeypatch.setenv(JMP_NAME, "testclient")
    monkeypatch.setenv(JMP_TOKEN, "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz")
    monkeypatch.setenv(JMP_ENDPOINT, "jumpstarter.my-lab.com:1443")
    monkeypatch.setenv(JMP_DRIVERS_ALLOW, "jumpstarter.drivers.*,vendorpackage.*")

    monkeypatch.delenv(missing_field)

    with pytest.raises(ValidationError):
        _ = ClientConfigV1Alpha1.from_env()


def test_client_config_from_file():
    CLIENT_CONFIG = """apiVersion: jumpstarter.dev/v1alpha1
kind: ClientConfig
metadata:
  namespace: default
  name: testclient
endpoint: jumpstarter.my-lab.com:1443
token: dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz
drivers:
  allow:
  - jumpstarter.drivers.*
  - vendorpackage.*
"""
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "my.client.yaml"
        path.write_text(CLIENT_CONFIG)
        config = ClientConfigV1Alpha1.from_file(path)
        assert config.alias == "my.client"
        assert config.metadata.namespace == "default"
        assert config.metadata.name == "testclient"
        assert config.endpoint == "jumpstarter.my-lab.com:1443"
        assert config.token == "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz"
        assert config.drivers.allow == ["jumpstarter.drivers.*", "vendorpackage.*"]
        assert config.drivers.unsafe is False


@pytest.mark.parametrize("invalid_field", ["apiVersion", "kind"])
def test_client_config_from_file_invalid_field_raises(invalid_field):
    CLIENT_CONFIG = {
        "apiVersion": "jumpstarter.dev/v1alpha1",
        "kind": "ClientConfig",
        "endpoint": "jumpstarter.my-lab.com:1443",
        "token": "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz",
        "drivers": {"allow": ["jumpstarter.drivers.*", "vendorpackage.*"]},
    }

    CLIENT_CONFIG[invalid_field] = "foo"
    with tempfile.NamedTemporaryFile(mode="w") as f:
        yaml.safe_dump(CLIENT_CONFIG, f, sort_keys=False)
        with pytest.raises(ValueError):
            _ = ClientConfigV1Alpha1.from_file(Path(f.name))


@pytest.mark.parametrize("missing_field", ["token", "endpoint", "drivers"])
def test_client_config_from_file_missing_field_raises(missing_field):
    CLIENT_CONFIG = {
        "apiVersion": "jumpstarter.dev/v1alpha1",
        "kind": "ClientConfig",
        "endpoint": "jumpstarter.my-lab.com:1443",
        "token": "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz",
        "drivers": {"allow": ["jumpstarter.drivers.*", "vendorpackage.*"]},
    }

    del CLIENT_CONFIG[missing_field]
    with tempfile.NamedTemporaryFile(mode="w") as f:
        yaml.safe_dump(CLIENT_CONFIG, f, sort_keys=False)
        with pytest.raises(ValidationError):
            _ = ClientConfigV1Alpha1.from_file(Path(f.name))


@pytest.mark.parametrize("invalid_field", ["allow"])
def test_client_config_from_file_invalid_drivers_field_raises(invalid_field):
    CLIENT_CONFIG: dict[str, Any] = {
        "apiVersion": "jumpstarter.dev/v1alpha1",
        "kind": "ClientConfig",
        "endpoint": "jumpstarter.my-lab.com:1443",
        "token": "dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz",
        "drivers": {"allow": ["jumpstarter.drivers.*", "vendorpackage.*"]},
    }

    CLIENT_CONFIG["drivers"][invalid_field] = "foo"  # ty: ignore[invalid-assignment]
    with tempfile.NamedTemporaryFile(mode="w") as f:
        yaml.safe_dump(CLIENT_CONFIG, f, sort_keys=False)
        with pytest.raises(ValidationError):
            _ = ClientConfigV1Alpha1.from_file(Path(f.name))


def test_client_config_load():
    with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
        f.write("")
        f.close()
        with (
            patch.object(ClientConfigV1Alpha1, "_get_path", return_value=Path(f.name)) as get_path_mock,
            patch.object( ClientConfigV1Alpha1, "from_file", return_value=ClientConfigV1Alpha1( alias="another", metadata=ObjectMeta(namespace="default", name="another"), endpoint="abc", token="123", drivers=ClientConfigV1Alpha1Drivers(allow=[], unsafe=False), ), ) as from_file_mock,  # noqa: E501
        ):
            value = ClientConfigV1Alpha1.load("another")
            assert value.alias == "another"
            get_path_mock.assert_called_once_with("another")
            from_file_mock.assert_called_once_with(Path(f.name))
            os.unlink(f.name)


def test_client_config_load_not_found_raises():
    with pytest.raises(FileNotFoundError):
        _ = ClientConfigV1Alpha1.load("1235jklhbafsvd90u1234fsad")


def test_client_config_save(monkeypatch: pytest.MonkeyPatch):
    CLIENT_CONFIG = """apiVersion: jumpstarter.dev/v1alpha1
kind: ClientConfig
metadata:
  namespace: default
  name: testclient
endpoint: jumpstarter.my-lab.com:1443
tls:
  ca: ''
  insecure: false
token: dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz
grpcOptions: {}
drivers:
  allow:
  - jumpstarter.drivers.*
  - vendorpackage.*
  unsafe: false
shell:
  use_profiles: false
"""
    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz",
        drivers=ClientConfigV1Alpha1Drivers(allow=["jumpstarter.drivers.*", "vendorpackage.*"], unsafe=False),
        shell=ShellConfigV1Alpha1(use_profiles=False),
    )
    with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
        with (
            patch.object(ClientConfigV1Alpha1, "_get_path", return_value=Path(f.name)) as _get_path_mock,
            patch.object(ClientConfigV1Alpha1, "ensure_exists"),
        ):
            ClientConfigV1Alpha1.save(config)
            with open(f.name) as loaded:
                value = loaded.read()
                assert value == CLIENT_CONFIG
        _get_path_mock.assert_called_once_with("testclient")
        os.unlink(f.name)


@pytest.mark.parametrize("override_path", [False, True])
def test_client_config_save_loaded_path(tmp_path, monkeypatch, override_path):
    clients = tmp_path / "clients"
    monkeypatch.setattr(ClientConfigV1Alpha1, "CLIENT_CONFIGS_PATH", clients)
    source = tmp_path / "external" / "client.yaml"
    config = ClientConfigV1Alpha1(metadata=ObjectMeta(namespace="test", name="test"), token="old-token")
    ClientConfigV1Alpha1.save(config, source)
    loaded = ClientConfigV1Alpha1.from_file(source)
    loaded.token = "new-token"
    destination = tmp_path / "copy" / "client.yaml" if override_path else source

    saved = ClientConfigV1Alpha1.save(loaded, destination if override_path else None)

    assert saved == destination
    assert ClientConfigV1Alpha1.from_file(destination).token == "new-token"
    assert not (clients / "client.yaml").exists()
    if override_path:
        assert ClientConfigV1Alpha1.from_file(source).token == "old-token"


def test_client_config_save_explicit_path():
    CLIENT_CONFIG = """apiVersion: jumpstarter.dev/v1alpha1
kind: ClientConfig
metadata:
  namespace: default
  name: testclient
endpoint: jumpstarter.my-lab.com:1443
tls:
  ca: ''
  insecure: false
token: dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz
grpcOptions: {}
drivers:
  allow:
  - jumpstarter.drivers.*
  - vendorpackage.*
  unsafe: false
shell:
  use_profiles: false
"""
    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz",
        drivers=ClientConfigV1Alpha1Drivers(allow=["jumpstarter.drivers.*", "vendorpackage.*"], unsafe=False),
        shell=ShellConfigV1Alpha1(use_profiles=False),
    )
    with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
        with patch.object(ClientConfigV1Alpha1, "ensure_exists"):
            ClientConfigV1Alpha1.save(config, f.name)
            with open(f.name) as loaded:
                value = loaded.read()
                assert value == CLIENT_CONFIG
        os.unlink(f.name)


def test_client_config_save_unsafe_drivers():
    CLIENT_CONFIG = """apiVersion: jumpstarter.dev/v1alpha1
kind: ClientConfig
metadata:
  namespace: default
  name: testclient
endpoint: jumpstarter.my-lab.com:1443
tls:
  ca: ''
  insecure: false
token: dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz
grpcOptions: {}
drivers:
  allow: []
  unsafe: true
shell:
  use_profiles: false
"""
    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz",
        drivers=ClientConfigV1Alpha1Drivers(allow=[], unsafe=True),
        shell=ShellConfigV1Alpha1(use_profiles=False),
    )
    with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
        with patch.object(ClientConfigV1Alpha1, "ensure_exists"):
            ClientConfigV1Alpha1.save(config, f.name)
            with open(f.name) as loaded:
                value = loaded.read()
                assert value == CLIENT_CONFIG
        os.unlink(f.name)


def test_client_config_save_custom_lease_timeout():
    """Non-default lease values should be preserved in saved config."""
    CLIENT_CONFIG = """apiVersion: jumpstarter.dev/v1alpha1
kind: ClientConfig
metadata:
  namespace: default
  name: testclient
endpoint: jumpstarter.my-lab.com:1443
tls:
  ca: ''
  insecure: false
token: dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz
grpcOptions: {}
drivers:
  allow: []
  unsafe: false
shell:
  use_profiles: false
leases:
  acquisition_timeout: 3600
  dial_timeout: 60.0
  retry_timeout: 300.0
"""
    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz",
        leases=ClientConfigV1Alpha1Lease(acquisition_timeout=3600),
    )
    with tempfile.NamedTemporaryFile(mode="w", delete=False) as f:
        with patch.object(ClientConfigV1Alpha1, "ensure_exists"):
            ClientConfigV1Alpha1.save(config, f.name)
            with open(f.name) as loaded:
                value = loaded.read()
                assert value == CLIENT_CONFIG
        os.unlink(f.name)


def test_client_config_exists():
    with patch.object(
        ClientConfigV1Alpha1, "_get_path", return_value=Path("/users/adsf/.config/jumpstarter/clients/abc.yaml")
    ) as _get_path_mock:
        assert ClientConfigV1Alpha1.exists("abc") is False
        _get_path_mock.assert_called_once_with("abc")


def test_client_config_list(monkeypatch: pytest.MonkeyPatch):
    CLIENT_CONFIG = """apiVersion: jumpstarter.dev/v1alpha1
kind: ClientConfig
metadata:
  namespace: default
  name: testclient
endpoint: jumpstarter.my-lab.com:1443
token: dGhpc2lzYXRva2VuLTEyMzQxMjM0MTIzNEyMzQtc2Rxd3Jxd2VycXdlcnF3ZXJxd2VyLTEyMzQxMjM0MTIz
drivers:
  allow:
  - jumpstarter.drivers.*
  - vendorpackage.*
"""
    with tempfile.TemporaryDirectory() as d:
        with open(Path(d) / "testclient.yaml", "w") as f:
            f.write(CLIENT_CONFIG)
            f.close()

        monkeypatch.setattr(ClientConfigV1Alpha1, "CLIENT_CONFIGS_PATH", Path(d))
        configs = ClientConfigV1Alpha1.list().items
        assert len(configs) == 1
        assert configs[0].alias == "testclient"


def test_client_config_list_none(monkeypatch: pytest.MonkeyPatch):
    with tempfile.TemporaryDirectory() as d:
        monkeypatch.setattr(ClientConfigV1Alpha1, "CLIENT_CONFIGS_PATH", Path(d))
        configs = ClientConfigV1Alpha1.list().items
        assert len(configs) == 0


def test_client_config_list_not_found_returns_empty(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ClientConfigV1Alpha1, "CLIENT_CONFIGS_PATH", Path("/homeless-shelter"))
    configs = ClientConfigV1Alpha1.list().items
    assert len(configs) == 0


def test_client_config_delete():
    with (
        tempfile.NamedTemporaryFile(mode="w", delete=False) as f,
        patch.object(ClientConfigV1Alpha1, "_get_path", return_value=Path(f.name)) as _get_path_mock,
    ):
        f.write("")
        f.close()
        ClientConfigV1Alpha1.delete("testclient")
        _get_path_mock.assert_called_once_with("testclient")
        assert os.path.exists(f.name) is False


def test_client_config_delete_does_not_exist_raises():
    with patch.object(
        ClientConfigV1Alpha1, "_get_path", return_value=Path("/asdf/2134/cv/clients/xyz.yaml")
    ) as _get_path_mock:
        with pytest.raises(FileNotFoundError):
            ClientConfigV1Alpha1.delete("xyz")
        _get_path_mock.assert_called_once_with("xyz")


@pytest.mark.anyio
async def test_create_lease_passes_exporter_name():
    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="token",
        drivers=ClientConfigV1Alpha1Drivers(allow=["jumpstarter.drivers.*"], unsafe=False),
    )
    mock_service = Mock()
    mock_service.CreateLease = AsyncMock(return_value="lease")

    with (
        patch("jumpstarter.config.client.ClientConfigV1Alpha1.channel", AsyncMock(return_value=Mock())),
        patch("jumpstarter.config.client.ClientService", return_value=mock_service),
    ):
        result = await config.create_lease(
            selector=None,
            exporter_name="laptop-test-exporter",
            duration=timedelta(minutes=5),
        )

    assert result == "lease"
    mock_service.CreateLease.assert_awaited_once_with(
        selector=None,
        exporter_name="laptop-test-exporter",
        duration=timedelta(minutes=5),
        begin_time=None,
        lease_id=None,
        tags=None,
        allow_disabled=False,
        context=None,
        shared_with=None,
    )


@pytest.mark.anyio
async def test_get_lease_calls_get_lease():
    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="token",
        drivers=ClientConfigV1Alpha1Drivers(allow=["jumpstarter.drivers.*"], unsafe=False),
    )
    mock_service = Mock()
    mock_service.GetLease = AsyncMock(return_value="lease")

    with (
        patch("jumpstarter.config.client.ClientConfigV1Alpha1.channel", AsyncMock(return_value=Mock())),
        patch("jumpstarter.config.client.ClientService", return_value=mock_service),
    ):
        result = await config.get_lease(name="01a0153c-277c-7992-9476-8ff0f68ba6f8")

    assert result == "lease"
    mock_service.GetLease.assert_awaited_once_with(name="01a0153c-277c-7992-9476-8ff0f68ba6f8")


@pytest.mark.anyio
async def test_list_leases_paginates():
    from jumpstarter.client.grpc import Lease, LeaseList

    lease_a = Lease(
        namespace="default", name="lease-a", selector="env=test",
        duration=timedelta(hours=1), client="c", exporter="e", conditions=[],
    )
    lease_b = Lease(
        namespace="default", name="lease-b", selector="env=test",
        duration=timedelta(hours=1), client="c", exporter="e", conditions=[],
    )
    lease_c = Lease(
        namespace="default", name="lease-c", selector="env=test",
        duration=timedelta(hours=1), client="c", exporter="e", conditions=[],
    )

    page1 = LeaseList(leases=[lease_a], next_page_token="token1")
    page2 = LeaseList(leases=[lease_b], next_page_token="token2")
    page3 = LeaseList(leases=[lease_c], next_page_token="")

    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="token",
        drivers=ClientConfigV1Alpha1Drivers(allow=["jumpstarter.drivers.*"], unsafe=False),
    )

    mock_service = Mock()
    mock_service.ListLeases = AsyncMock(side_effect=[page1, page2, page3])

    with (
        patch("jumpstarter.config.client.ClientConfigV1Alpha1.channel", AsyncMock(return_value=Mock())),
        patch("jumpstarter.config.client.ClientService", return_value=mock_service),
    ):
        result = await config.list_leases(filter=None, only_active=False)

    assert len(result.leases) == 3
    assert [lease.name for lease in result.leases] == ["lease-a", "lease-b", "lease-c"]
    assert result.next_page_token is None
    assert mock_service.ListLeases.await_count == 3
    calls = mock_service.ListLeases.call_args_list
    assert calls[0].kwargs["page_size"] == 100
    assert calls[0].kwargs["page_token"] is None
    assert calls[1].kwargs["page_token"] == "token1"
    assert calls[2].kwargs["page_token"] == "token2"


@pytest.mark.anyio
async def test_list_leases_single_page():
    from jumpstarter.client.grpc import Lease, LeaseList

    lease_a = Lease(
        namespace="default", name="lease-a", selector="env=test",
        duration=timedelta(hours=1), client="c", exporter="e", conditions=[],
    )

    page1 = LeaseList(leases=[lease_a], next_page_token="")

    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="token",
        drivers=ClientConfigV1Alpha1Drivers(allow=["jumpstarter.drivers.*"], unsafe=False),
    )

    mock_service = Mock()
    mock_service.ListLeases = AsyncMock(return_value=page1)

    with (
        patch("jumpstarter.config.client.ClientConfigV1Alpha1.channel", AsyncMock(return_value=Mock())),
        patch("jumpstarter.config.client.ClientService", return_value=mock_service),
    ):
        result = await config.list_leases(filter=None, only_active=True)

    assert len(result.leases) == 1
    assert result.leases[0].name == "lease-a"
    mock_service.ListLeases.assert_awaited_once()


@pytest.mark.anyio
async def test_list_exporters_paginates():
    from jumpstarter.client.grpc import Exporter, ExporterList

    exp_a = Exporter(
        namespace="default", name="exporter-a", labels={"env": "test"},
        online=True, lease=None,
    )
    exp_b = Exporter(
        namespace="default", name="exporter-b", labels={"env": "test"},
        online=True, lease=None,
    )

    page1 = ExporterList(exporters=[exp_a], next_page_token="tok1")
    page2 = ExporterList(exporters=[exp_b], next_page_token="")

    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="token",
        drivers=ClientConfigV1Alpha1Drivers(allow=["jumpstarter.drivers.*"], unsafe=False),
    )

    mock_service = Mock()
    mock_service.ListExporters = AsyncMock(side_effect=[page1, page2])

    with (
        patch("jumpstarter.config.client.ClientConfigV1Alpha1.channel", AsyncMock(return_value=Mock())),
        patch("jumpstarter.config.client.ClientService", return_value=mock_service),
    ):
        result = await config.list_exporters(filter=None)

    assert len(result.exporters) == 2
    assert [e.name for e in result.exporters] == ["exporter-a", "exporter-b"]
    assert result.next_page_token is None
    assert mock_service.ListExporters.await_count == 2
    calls = mock_service.ListExporters.call_args_list
    assert calls[0].kwargs["page_size"] == 100
    assert calls[0].kwargs["page_token"] is None
    assert calls[1].kwargs["page_token"] == "tok1"


@pytest.mark.anyio
async def test_list_exporters_with_leases_propagates_page_size():
    from jumpstarter.client.grpc import Exporter, ExporterList, Lease, LeaseList

    exp = Exporter(
        namespace="default", name="exporter-a", labels={"env": "test"},
        online=True, lease=None,
    )
    lease = Lease(
        namespace="default", name="lease-a", selector="env=test",
        duration=timedelta(hours=1), client="c", exporter="exporter-a",
        conditions=[],
    )

    exporter_page = ExporterList(exporters=[exp], next_page_token="")
    lease_page = LeaseList(leases=[lease], next_page_token="")

    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="token",
        drivers=ClientConfigV1Alpha1Drivers(allow=["jumpstarter.drivers.*"], unsafe=False),
    )

    mock_service = Mock()
    mock_service.ListExporters = AsyncMock(return_value=exporter_page)
    mock_service.ListLeases = AsyncMock(return_value=lease_page)

    with (
        patch("jumpstarter.config.client.ClientConfigV1Alpha1.channel", AsyncMock(return_value=Mock())),
        patch("jumpstarter.config.client.ClientService", return_value=mock_service),
    ):
        await config.list_exporters(filter=None, include_leases=True, page_size=50)

    lease_calls = mock_service.ListLeases.call_args_list
    assert lease_calls[0].kwargs["page_size"] == 50


def test_client_config_list_redacts_credentials_by_default():
    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="secret-token",
        refresh_token="secret-refresh-token",
        drivers=ClientConfigV1Alpha1Drivers(allow=["jumpstarter.drivers.*"], unsafe=False),
    )
    configs = ClientConfigListV1Alpha1(currentConfig="testclient", items=[config])

    dumped = configs.model_dump(mode="json", by_alias=True)
    assert "token" not in dumped["items"][0]
    assert "refresh_token" not in dumped["items"][0]
    assert "secret-token" not in configs.model_dump_json()
    assert "secret-token" not in configs.dump_json()
    assert "secret-token" not in configs.dump_yaml()

    configs.include_credentials = True
    dumped = configs.model_dump(mode="json", by_alias=True)
    assert dumped["items"][0]["token"] == "secret-token"
    assert dumped["items"][0]["refresh_token"] == "secret-refresh-token"


@pytest.mark.anyio
async def test_list_exporters_with_leases_preserves_exporter_fields():
    from jumpstarter.client.grpc import Exporter, ExporterList, Lease, LeaseList
    from jumpstarter.common.enums import ExporterStatus

    exp = Exporter(
        namespace="default",
        name="exporter-a",
        labels={"env": "test"},
        online=True,
        status=ExporterStatus.LEASE_READY,
        enabled=True,
        deprecated_labels={"old": "label"},
        lease=None,
    )
    unleased = Exporter(
        namespace="default",
        name="exporter-b",
        labels={},
        online=False,
        status=ExporterStatus.OFFLINE,
        enabled=False,
        lease=None,
    )
    condition = kubernetes_pb2.Condition(type="Ready", status="True")
    lease = Lease(
        namespace="default",
        name="lease-a",
        selector="env=test",
        duration=timedelta(hours=1),
        client="c",
        exporter="exporter-a",
        effective_begin_time=datetime(2026, 1, 1, tzinfo=UTC),
        conditions=[condition],
    )

    exporter_page = ExporterList(exporters=[exp, unleased], next_page_token="")
    lease_page = LeaseList(leases=[lease], next_page_token="")

    config = ClientConfigV1Alpha1(
        alias="testclient",
        metadata=ObjectMeta(namespace="default", name="testclient"),
        endpoint="jumpstarter.my-lab.com:1443",
        token="token",
        drivers=ClientConfigV1Alpha1Drivers(allow=["jumpstarter.drivers.*"], unsafe=False),
    )

    mock_service = Mock()
    mock_service.ListExporters = AsyncMock(return_value=exporter_page)
    mock_service.ListLeases = AsyncMock(return_value=lease_page)

    with (
        patch("jumpstarter.config.client.ClientConfigV1Alpha1.channel", AsyncMock(return_value=Mock())),
        patch("jumpstarter.config.client.ClientService", return_value=mock_service),
    ):
        result = await config.list_exporters(
            filter=None, include_leases=True, include_online=True, include_status=True
        )

    leased, offline = result.exporters
    assert leased.lease is not None and leased.lease.name == "lease-a"
    assert leased.status == ExporterStatus.LEASE_READY
    assert leased.enabled is True
    assert leased.online is True
    assert leased.labels == {"env": "test"}
    assert leased.deprecated_labels == {"old": "label"}
    assert offline.lease is None
    assert offline.status == ExporterStatus.OFFLINE
    assert offline.enabled is False

    dumped = result.model_dump(mode="json")["exporters"][0]
    assert dumped["status"] is not None
    assert dumped["lease"]["name"] == "lease-a"


@pytest.mark.anyio
async def test_a_channel_sends_the_token_the_config_holds_at_each_call():
    """A refreshed token reaches the channels opened before it, such as a lease's"""

    async def answer(_request, _context):
        return jumpstarter_pb2.DialResponse(router_endpoint="unused", router_token="unused")

    async with recording_controller(answer) as controller:
        config = ClientConfigV1Alpha1(
            metadata=ObjectMeta(namespace="default", name="alice"),
            endpoint=controller.endpoint,
            tls=controller.tls,
            token="before",
        )
        async with await config.channel() as channel:
            dial = jumpstarter_pb2_grpc.ControllerServiceStub(channel).Dial
            await dial(jumpstarter_pb2.DialRequest(lease_name="lease-1"))
            config.token = "after"
            await dial(jumpstarter_pb2.DialRequest(lease_name="lease-1"))

    assert controller.tokens["lease-1"] == ["before", "after"]
