from unittest.mock import MagicMock, patch

import pytest
from pysnmp.entity import config as snmp_config

from jumpstarter_driver_snmp.driver import AuthProtocol, PrivProtocol, SNMPError, SNMPServer, SNMPVersion

pytestmark = pytest.mark.anyio


class MockMibObject:
    def getInstIdFromIndices(self, *args):
        return (1, 3, 6)


def setup_mock_snmp_engine():
    mock_engine = MagicMock()
    mock_builder = MagicMock()

    mock_entry = MockMibObject()
    mock_builder.import_symbols.return_value = [mock_entry]
    mock_engine.get_mib_builder.return_value = mock_builder

    mock_engine.transport_dispatcher = MagicMock()
    mock_engine.transport_dispatcher.start = MagicMock()
    mock_engine.transport_dispatcher.stop = MagicMock()

    return mock_engine


@pytest.mark.parametrize(
    "auth_config",
    [
        {
            "user": "usr-no-auth",
            "auth_protocol": AuthProtocol.NONE,
            "auth_key": None,
            "priv_protocol": PrivProtocol.NONE,
            "priv_key": None,
            "expected_args_len": 2,  # only user and engine args for noAuth
        },
        {
            "user": "usr-md5-none",
            "auth_protocol": AuthProtocol.MD5,
            "auth_key": "authkey1",
            "priv_protocol": PrivProtocol.NONE,
            "priv_key": None,
            "expected_args_len": 4,  # engine, user, auth_protocol, auth_key
        },
        {
            "user": "usr-sha-des",
            "auth_protocol": AuthProtocol.SHA,
            "auth_key": "authkey1",
            "priv_protocol": PrivProtocol.DES,
            "priv_key": "privkey1",
            "expected_args_len": 6,  # engine, user, auth_protocol, auth_key, priv_protocol, priv_key
        },
    ],
)
async def test_snmp_auth_configurations(auth_config):
    """Test different SNMP authentication configurations"""
    with (
        patch("pysnmp.entity.config.add_v3_user") as mock_add_user,
        patch("pysnmp.entity.engine.SnmpEngine", return_value=setup_mock_snmp_engine()),
        patch("pysnmp.entity.config.add_target_parameters"),
        patch("pysnmp.entity.config.add_target_address"),
        patch("pysnmp.entity.config.add_transport"),
    ):
        server = SNMPServer(
            host="localhost",
            user=auth_config["user"],
            plug=1,
            auth_protocol=auth_config["auth_protocol"],
            auth_key=auth_config["auth_key"],
            priv_protocol=auth_config["priv_protocol"],
            priv_key=auth_config["priv_key"],
        )

        server._setup_snmp()

        args, _ = mock_add_user.call_args

        assert len(args) == auth_config["expected_args_len"]

        assert args[1] == auth_config["user"]

        if auth_config["auth_protocol"] != AuthProtocol.NONE:
            if auth_config["auth_protocol"] == AuthProtocol.MD5:
                expected_auth = snmp_config.USM_AUTH_HMAC96_MD5
            else:
                expected_auth = snmp_config.USM_AUTH_HMAC96_SHA

            assert args[2] == expected_auth
            assert args[3] == auth_config["auth_key"]

        if auth_config["priv_protocol"] != PrivProtocol.NONE:
            if auth_config["priv_protocol"] == PrivProtocol.DES:
                expected_priv = snmp_config.USM_PRIV_CBC56_DES
            else:
                expected_priv = snmp_config.USM_PRIV_CFB128_AES

            assert args[4] == expected_priv
            assert args[5] == auth_config["priv_key"]


@patch("pysnmp.entity.config.add_v3_user")
@patch("pysnmp.entity.engine.SnmpEngine")
async def test_power_on_command(mock_engine, mock_add_user):
    """Test power on command execution"""
    mock_engine.return_value = setup_mock_snmp_engine()

    with (
        patch("pysnmp.entity.rfc3413.cmdgen.SetCommandGenerator.send_varbinds") as mock_send,
        patch("pysnmp.entity.config.add_target_parameters"),
        patch("pysnmp.entity.config.add_target_address"),
        patch("pysnmp.entity.config.add_transport"),
    ):
        server = SNMPServer(host="localhost", user="testuser", plug=1)

        def side_effect(*args):
            callback = args[-1]
            callback(None, None, None, None, None, [], None)

        mock_send.side_effect = side_effect

        result = await server.on()
        assert "Power ON command sent successfully" in result
        mock_send.assert_called_once()


@patch("pysnmp.entity.config.add_v3_user")
@patch("pysnmp.entity.engine.SnmpEngine")
async def test_power_off_command(mock_engine, mock_add_user):
    """Test power off command execution"""
    mock_engine.return_value = setup_mock_snmp_engine()

    with (
        patch("pysnmp.entity.rfc3413.cmdgen.SetCommandGenerator.send_varbinds") as mock_send,
        patch("pysnmp.entity.config.add_target_parameters"),
        patch("pysnmp.entity.config.add_target_address"),
        patch("pysnmp.entity.config.add_transport"),
    ):
        server = SNMPServer(host="localhost", user="testuser", plug=1)

        def side_effect(*args):
            callback = args[-1]
            callback(None, None, None, None, None, [], None)

        mock_send.side_effect = side_effect

        result = await server.off()
        assert "Power OFF command sent successfully" in result
        mock_send.assert_called_once()


@patch("pysnmp.entity.config.add_v3_user")
@patch("pysnmp.entity.engine.SnmpEngine")
async def test_power_writes_default_values(mock_engine, mock_add_user):
    """Default on/off values (1/0) preserve the existing behavior"""
    mock_engine.return_value = setup_mock_snmp_engine()

    with (
        patch("pysnmp.entity.rfc3413.cmdgen.SetCommandGenerator.send_varbinds") as mock_send,
        patch("pysnmp.entity.config.add_target_parameters"),
        patch("pysnmp.entity.config.add_target_address"),
        patch("pysnmp.entity.config.add_transport"),
    ):
        server = SNMPServer(host="localhost", user="testuser", plug=1)

        written = {}

        def side_effect(*args):
            written["value"] = int(args[-2][0][1])
            callback = args[-1]
            callback(None, None, None, None, None, [], None)

        mock_send.side_effect = side_effect

        await server.on()
        assert written["value"] == 1

        await server.off()
        assert written["value"] == 0


@patch("pysnmp.entity.config.add_v3_user")
@patch("pysnmp.entity.engine.SnmpEngine")
async def test_power_writes_configured_values(mock_engine, mock_add_user):
    """Configured on/off values are written (APC PowerNet: 1=on/2=off)"""
    mock_engine.return_value = setup_mock_snmp_engine()

    with (
        patch("pysnmp.entity.rfc3413.cmdgen.SetCommandGenerator.send_varbinds") as mock_send,
        patch("pysnmp.entity.config.add_target_parameters"),
        patch("pysnmp.entity.config.add_target_address"),
        patch("pysnmp.entity.config.add_transport"),
    ):
        server = SNMPServer(host="localhost", user="testuser", plug=1, on_value=1, off_value=2)

        written = {}

        def side_effect(*args):
            written["value"] = int(args[-2][0][1])
            callback = args[-1]
            callback(None, None, None, None, None, [], None)

        mock_send.side_effect = side_effect

        await server.off()
        assert written["value"] == 2

        await server.on()
        assert written["value"] == 1


@pytest.mark.parametrize(
    ("config_", "message"),
    [
        ({}, "user is required for SNMP v3"),
        ({"user": "u", "community": "c"}, "community is only used"),
        ({"version": SNMPVersion.V1}, "community is required for SNMP v1"),
        ({"version": SNMPVersion.V2C, "community": "c", "user": "u"}, "user only apply to SNMP v3"),
        (
            {"version": SNMPVersion.V2C, "community": "c", "auth_protocol": AuthProtocol.MD5, "auth_key": "k"},
            "auth_protocol, auth_key only apply to SNMP v3",
        ),
        ({"version": SNMPVersion.V1, "community": "c", "priv_key": "k"}, "priv_key only apply to SNMP v3"),
        ({"version": 2, "community": "c"}, 'version must be "1", "2c" or "3", not 2'),
        ({"version": "v3", "user": "u"}, 'version must be "1", "2c" or "3"'),
        ({"user": "u", "auth_protocol": AuthProtocol.MD5}, "Authentication key required"),
        (
            {"user": "u", "auth_protocol": AuthProtocol.SHA, "auth_key": "k", "priv_protocol": PrivProtocol.AES},
            "Both auth_key and priv_key required",
        ),
    ],
)
def test_invalid_config(config_, message):
    # The host does not resolve, so each row also shows that the config is
    # validated before the hostname lookup.
    with pytest.raises(SNMPError, match=message):
        SNMPServer(host="jumpstarter.invalid", plug=1, **config_)


@pytest.mark.parametrize(
    ("version", "expected"),
    [(1, SNMPVersion.V1), ("1", SNMPVersion.V1), ("2c", SNMPVersion.V2C), ("2C", SNMPVersion.V2C)],
)
def test_version_from_yaml(version, expected):
    """Versions as YAML gives them: unquoted numbers and any case."""
    server = SNMPServer(host="127.0.0.1", plug=1, version=version, community="c")
    assert server.version is expected


def test_v3_version_from_yaml():
    # An int, as YAML gives an unquoted `version: 3`.
    server = SNMPServer(host="127.0.0.1", plug=1, version=3, user="u")  # ty: ignore[invalid-argument-type]
    assert server.version is SNMPVersion.V3
