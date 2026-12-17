import socket
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Any, Literal

from anyio import Event, fail_after
from pysnmp.carrier.asyncio.dgram import udp
from pysnmp.entity import config, engine
from pysnmp.entity.rfc3413 import cmdgen
from pysnmp.proto import rfc1902

from jumpstarter.driver import Driver, export


class AuthProtocol(str, Enum):
    NONE = "NONE"
    MD5 = "MD5"
    SHA = "SHA"


class PrivProtocol(str, Enum):
    NONE = "NONE"
    DES = "DES"
    AES = "AES"


class SNMPVersion(str, Enum):
    V1 = "1"
    V2C = "2c"
    V3 = "3"


_AUTH_PROTOCOLS = {
    AuthProtocol.NONE: config.USM_AUTH_NONE,
    AuthProtocol.MD5: config.USM_AUTH_HMAC96_MD5,
    AuthProtocol.SHA: config.USM_AUTH_HMAC96_SHA,
}

_PRIV_PROTOCOLS = {
    PrivProtocol.NONE: config.USM_PRIV_NONE,
    PrivProtocol.DES: config.USM_PRIV_CBC56_DES,
    PrivProtocol.AES: config.USM_PRIV_CFB128_AES,
}


class PowerState(IntEnum):
    OFF = 0
    ON = 1


class SNMPError(Exception):
    """Base exception for SNMP errors"""


@dataclass(frozen=True)
class _Community:
    """SNMP v1 or v2c credentials: a community string."""

    community: str
    # SNMP message processing model (RFC 3412): 0 for v1, 1 for v2c.
    message_model: int

    def add_to(self, snmp_engine: engine.SnmpEngine):
        config.add_v1_system(snmp_engine, "my-area", self.community)
        config.add_target_parameters(snmp_engine, "my-creds", "my-area", "noAuthNoPriv", self.message_model)


@dataclass(frozen=True)
class _V3User:
    """SNMPv3 credentials: a USM user, its keys, and their security level."""

    user: str
    security_level: Literal["noAuthNoPriv", "authNoPriv", "authPriv"]
    # pysnmp's USM protocol OIDs, e.g. config.USM_AUTH_HMAC96_SHA.
    auth_protocol: tuple[int, ...] = config.USM_AUTH_NONE
    auth_key: str | None = field(default=None, repr=False)
    priv_protocol: tuple[int, ...] = config.USM_PRIV_NONE
    priv_key: str | None = field(default=None, repr=False)

    def add_to(self, snmp_engine: engine.SnmpEngine):
        if self.security_level == "noAuthNoPriv":
            config.add_v3_user(snmp_engine, self.user)
        elif self.security_level == "authNoPriv":
            config.add_v3_user(snmp_engine, self.user, self.auth_protocol, self.auth_key)
        else:
            config.add_v3_user(
                snmp_engine, self.user, self.auth_protocol, self.auth_key, self.priv_protocol, self.priv_key
            )
        config.add_target_parameters(snmp_engine, "my-creds", self.user, self.security_level, 3)


@dataclass(kw_only=True)
class SNMPServer(Driver):
    """SNMP Power Control Driver"""

    driver_type = "power"

    host: str = field()
    # SNMP v3 user; v1 and v2c use a community instead.
    user: str | None = field(default=None)
    port: int = field(default=161)
    plug: int = field()
    version: SNMPVersion = field(default=SNMPVersion.V3)
    # SNMP v1/v2c community with write access to the outlet OIDs.
    community: str | None = field(default=None)
    oid: str = field(default="1.3.6.1.4.1.13742.6.4.1.2.1.2.1")
    auth_protocol: AuthProtocol = field(default=AuthProtocol.NONE)
    auth_key: str | None = field(default=None)
    priv_protocol: PrivProtocol = field(default=PrivProtocol.NONE)
    priv_key: str | None = field(default=None)
    # Integer values written to the control OID for power on/off. Most PDUs
    # use 1=on/0=off, but some vendors differ -- e.g. APC PowerNet uses
    # 1=on/2=off (immediateOn/immediateOff), where the default off value (0)
    # is ignored by the PDU.
    on_value: int = field(default=PowerState.ON.value)
    off_value: int = field(default=PowerState.OFF.value)
    timeout: float = field(default=5.0)

    def __post_init__(self):
        if hasattr(super(), "__post_init__"):
            super().__post_init__()

        self._credentials = self._build_credentials()

        try:
            self.ip_address = socket.gethostbyname(self.host)
            self.logger.debug(f"Resolved {self.host} to {self.ip_address}")
        except socket.gaierror as e:
            raise SNMPError(f"Failed to resolve hostname {self.host}: {e}") from e

        self.full_oid = tuple(int(x) for x in self.oid.split(".")) + (self.plug,)

    def _build_credentials(self) -> _Community | _V3User:
        """Normalize ``version`` and build the credentials it uses."""
        if not isinstance(self.version, SNMPVersion):
            # YAML gives an unquoted version as an int, e.g. `version: 1`.
            try:
                self.version = SNMPVersion(str(self.version).lower())
            except ValueError:
                raise SNMPError(f'version must be "1", "2c" or "3", not {self.version!r}') from None

        if self.version == SNMPVersion.V3:
            return self._build_v3_user()
        return self._build_community()

    def _build_community(self) -> _Community:
        """Check the SNMP v1/v2c settings and build the community they describe."""
        if not self.community:
            raise SNMPError(f"community is required for SNMP v{self.version.value}")
        v3_only = {
            "user": self.user is not None,
            "auth_protocol": self.auth_protocol != AuthProtocol.NONE,
            "auth_key": self.auth_key is not None,
            "priv_protocol": self.priv_protocol != PrivProtocol.NONE,
            "priv_key": self.priv_key is not None,
        }
        if given := [name for name, is_set in v3_only.items() if is_set]:
            raise SNMPError(f"{', '.join(given)} only apply to SNMP v3")
        return _Community(self.community, message_model=0 if self.version == SNMPVersion.V1 else 1)

    def _build_v3_user(self) -> _V3User:
        """Check the SNMPv3 settings and build the user they describe."""
        if not self.user:
            raise SNMPError("user is required for SNMP v3")
        if self.community is not None:
            raise SNMPError('community is only used with SNMP version "1" or "2c"')

        if self.auth_protocol == AuthProtocol.NONE:
            return _V3User(self.user, "noAuthNoPriv")

        auth_protocol = _AUTH_PROTOCOLS[self.auth_protocol]
        if self.priv_protocol == PrivProtocol.NONE:
            if not self.auth_key:
                raise SNMPError("Authentication key required when auth_protocol is specified")
            return _V3User(self.user, "authNoPriv", auth_protocol, self.auth_key)

        if not self.auth_key or not self.priv_key:
            raise SNMPError("Both auth_key and priv_key required for authenticated privacy")
        return _V3User(
            self.user, "authPriv", auth_protocol, self.auth_key, _PRIV_PROTOCOLS[self.priv_protocol], self.priv_key
        )

    def _setup_snmp(self):
        """
        Set up SNMP engine with the v3 user or the v1/v2c community.

        Note: This method should be called from an async context in Python 3.14+
        to ensure an event loop is available for UdpAsyncioTransport.
        """
        snmp_engine = engine.SnmpEngine()

        self._credentials.add_to(snmp_engine)

        config.add_target_address(
            snmp_engine,
            "my-target",
            udp.DOMAIN_NAME,
            (self.ip_address, self.port),
            "my-creds",
            timeout=int(self.timeout * 100),
        )

        # Python 3.14+: UdpAsyncioTransport will use the running event loop
        # This must be called from an async context
        config.add_transport(snmp_engine, udp.DOMAIN_NAME, udp.UdpAsyncioTransport().open_client_mode())

        return snmp_engine

    @classmethod
    def client(cls) -> str:
        return "jumpstarter_driver_snmp.client.SNMPServerClient"

    def _create_snmp_callback(self, result: dict[str, Any], response_received: Event):
        def callback(snmpEngine, sendRequestHandle, errorIndication, errorStatus, errorIndex, varBinds, cbCtx):
            self.logger.debug(f"Callback {errorIndication} {errorStatus} {errorIndex} {varBinds}")
            if errorIndication:
                self.logger.error(f"SNMP error: {errorIndication}")
                result["error"] = f"SNMP error: {errorIndication}"
            elif errorStatus:
                self.logger.error(f"SNMP status: {errorStatus}")
                result["error"] = (
                    f"SNMP error: {errorStatus.prettyPrint()} at "
                    f"{varBinds[int(errorIndex) - 1][0] if errorIndex else '?'}"
                )
            else:
                result["success"] = True
                for oid, val in varBinds:
                    self.logger.debug(f"{oid.prettyPrint()} = {val.prettyPrint()}")
            self.logger.debug(f"SNMP set result: {result}")
            response_received.set()

        return callback

    async def _run_snmp_dispatcher(self, snmp_engine: engine.SnmpEngine, response_received: Event):
        """Run the SNMP dispatcher until response is received"""
        snmp_engine.open_dispatcher()
        try:
            await response_received.wait()
        finally:
            snmp_engine.close_dispatcher()

    async def _snmp_set(self, state: PowerState):
        """
        Send an SNMP SET command to change power state.

        This method is now async to properly work with Python 3.14+
        which requires explicit event loop management.
        """
        result = {"success": False, "error": None}

        try:
            value = self.on_value if state == PowerState.ON else self.off_value
            self.logger.info(f"Sending power {state.name} command (i {value}) to {self.host}")

            # Create event in async context (required for Python 3.14+)
            response_received = Event()

            # Set up SNMP engine
            snmp_engine = self._setup_snmp()
            callback = self._create_snmp_callback(result, response_received)

            # Send the SNMP command
            cmdgen.SetCommandGenerator().send_varbinds(
                snmp_engine,
                "my-target",
                None,
                "",
                [(self.full_oid, rfc1902.Integer(value))],
                callback,
            )

            # Run dispatcher with timeout
            try:
                with fail_after(self.timeout):
                    await self._run_snmp_dispatcher(snmp_engine, response_received)
            except TimeoutError:
                self.logger.warning(f"SNMP operation timed out after {self.timeout} seconds")
                result["error"] = "SNMP operation timed out"

            if not result["success"]:
                raise SNMPError(result["error"] or "Unknown SNMP error")

            return f"Power {state.name} command sent successfully"

        except SNMPError:
            raise
        except Exception as e:
            error_msg = f"SNMP set failed: {e!s}"
            self.logger.error(error_msg)
            raise SNMPError(error_msg) from e

    @export
    async def on(self):
        """Turn power on (async method for Python 3.14+ compatibility)"""
        return await self._snmp_set(PowerState.ON)

    @export
    async def off(self):
        """Turn power off (async method for Python 3.14+ compatibility)"""
        return await self._snmp_set(PowerState.OFF)

    def close(self):
        """No cleanup needed since engines are created per operation"""
        if hasattr(super(), "close"):
            super().close()
