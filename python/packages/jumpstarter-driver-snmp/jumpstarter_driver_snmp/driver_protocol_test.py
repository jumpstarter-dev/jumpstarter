"""Protocol-level (integration) tests for the SNMP power driver.

These tests run a real in-process pysnmp agent on a loopback UDP port so the
driver performs actual SNMP SET traffic on the wire (SNMPv3 USM
authentication and privacy, v1/v2c communities, error-status propagation, and
timeouts), instead of mocking the pysnmp internals as in driver_test.py.
"""

from __future__ import annotations

import socket
import time
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from typing import Any, Self

import pytest
from anyio.from_thread import BlockingPortal, start_blocking_portal
from pysnmp.carrier.asyncio.dgram import udp
from pysnmp.entity import config, engine
from pysnmp.entity.rfc3413 import cmdrsp, context
from pysnmp.proto.api import v2c

from jumpstarter_driver_snmp.driver import AuthProtocol, PrivProtocol, SNMPError, SNMPServer, SNMPVersion

from jumpstarter.common.utils import serve

pytestmark = pytest.mark.anyio


class _RecordingSetResponder(cmdrsp.SetCommandResponder):
    """SET responder that records received varbinds and answers with a
    configurable SNMP error status."""

    def __init__(self, snmpEngine, snmpContext, agent: SnmpTestAgent):
        super().__init__(snmpEngine, snmpContext)
        self._agent = agent

    def handle_management_operation(self, snmpEngine, stateReference, contextName, PDU):
        varBinds = v2c.apiPDU.get_varbinds(PDU)
        request = snmpEngine.observer.get_execution_context("rfc3412.receiveMessage:request")
        self._agent.message_models.append(int(request["messageProcessingModel"]))
        self._agent.record([(tuple(int(component) for component in oid), int(value)) for oid, value in varBinds])
        self.send_varbinds(
            snmpEngine,
            stateReference,
            self._agent.error_status,
            self._agent.error_index,
            varBinds,
        )
        self.release_state_information(stateReference)


class SnmpTestAgent:
    """In-process SNMP agent serving SET requests on a loopback UDP port: SNMPv3
    for its user, and SNMP v1 and v2c for its community when one is given.

    Runs its own event loop in a background thread (an anyio blocking portal)
    so it can answer the driver while the driver runs on the test's loop.
    """

    def __init__(
        self,
        user: str = "agent-user",
        auth_protocol: Any = config.USM_AUTH_NONE,
        auth_key: str | None = None,
        priv_protocol: Any = config.USM_PRIV_NONE,
        priv_key: str | None = None,
        error_status: int = 0,
        error_index: int = 0,
        community: str | None = None,
    ):
        self.user = user
        self.community = community
        self.auth_protocol = auth_protocol
        self.auth_key = auth_key
        self.priv_protocol = priv_protocol
        self.priv_key = priv_key
        self.error_status = error_status
        self.error_index = error_index
        self.port: int = 0
        self.requests: list[list[tuple[tuple[int, ...], int]]] = []
        # SNMP message processing model of each request: 0 = v1, 1 = v2c, 3 = v3
        self.message_models: list[int] = []
        self._stack: ExitStack | None = None
        self._portal: BlockingPortal | None = None
        self._engine: Any = None
        self._responder: _RecordingSetResponder | None = None

    def start(self) -> SnmpTestAgent:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        stack = ExitStack()
        portal = stack.enter_context(start_blocking_portal())
        try:
            portal.call(self._setup, sock)
        except BaseException:
            stack.close()
            raise
        self._stack, self._portal = stack, portal
        return self

    def record(self, varbinds: list[tuple[tuple[int, ...], int]]):
        self.requests.append(varbinds)

    async def _setup(self, sock: socket.socket):
        self._engine = engine.SnmpEngine()
        config.add_v3_user(
            self._engine,
            self.user,
            self.auth_protocol,
            self.auth_key,
            self.priv_protocol,
            self.priv_key,
        )
        if self.community is not None:
            config.add_v1_system(self._engine, "agent-area", self.community)
        snmp_context = context.SnmpContext(self._engine)
        self._responder = _RecordingSetResponder(self._engine, snmp_context, self)
        # On first contact the client puts its own engine id on the wire as
        # contextEngineId. Register the responder against the empty
        # contextEngineId too, so the dispatcher's wildcard fallback matches
        # whatever engine id the client sends.
        self._engine.message_dispatcher.register_context_engine_id(
            b"", self._responder.SUPPORTED_PDU_TYPES, self._responder.process_pdu
        )
        transport = udp.UdpAsyncioTransport()
        transport.open_server_mode(sock=sock)
        config.add_transport(self._engine, udp.DOMAIN_NAME, transport)
        self._engine.open_dispatcher()

    def _shutdown(self):
        if self._responder is not None:
            self._engine.message_dispatcher.unregister_context_engine_id(b"", self._responder.SUPPORTED_PDU_TYPES)
            self._responder.close(self._engine)
        if self._engine is not None:
            self._engine.close_dispatcher()

    def stop(self):
        if self._stack is None:
            return
        assert self._portal is not None
        try:
            self._portal.call(self._shutdown)
        finally:
            self._stack.close()
            self._stack = self._portal = None

    def __enter__(self) -> Self:
        return self.start()  # ty: ignore[invalid-explicit-return]

    def __exit__(self, *exc_info):
        self.stop()


@contextmanager
def _blackhole_port() -> Generator[int, None, None]:
    """Yield a UDP port that is bound but never answers."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    try:
        yield sock.getsockname()[1]
    finally:
        sock.close()


async def test_on_sends_set_varbind_with_one():
    with SnmpTestAgent() as agent:
        server = SNMPServer(host="127.0.0.1", port=agent.port, user="agent-user", plug=1)
        result = await server.on()

    assert "Power ON" in result
    assert agent.requests == [[((1, 3, 6, 1, 4, 1, 13742, 6, 4, 1, 2, 1, 2, 1, 1), 1)]]


async def test_off_sends_set_varbind_with_zero():
    with SnmpTestAgent() as agent:
        server = SNMPServer(host="127.0.0.1", port=agent.port, user="agent-user", plug=1)
        result = await server.off()

    assert "Power OFF" in result
    assert agent.requests == [[((1, 3, 6, 1, 4, 1, 13742, 6, 4, 1, 2, 1, 2, 1, 1), 0)]]


async def test_custom_oid_and_plug_sent_on_wire():
    with SnmpTestAgent() as agent:
        server = SNMPServer(
            host="127.0.0.1",
            port=agent.port,
            user="agent-user",
            plug=7,
            oid="1.3.6.1.2.1.95",
        )
        await server.off()

    assert agent.requests == [[((1, 3, 6, 1, 2, 1, 95, 7), 0)]]


@pytest.mark.parametrize(
    ("driver_auth", "usm_auth"),
    [
        (AuthProtocol.MD5, config.USM_AUTH_HMAC96_MD5),
        (AuthProtocol.SHA, config.USM_AUTH_HMAC96_SHA),
    ],
)
async def test_auth_no_priv(driver_auth, usm_auth):
    with SnmpTestAgent(auth_protocol=usm_auth, auth_key="correct-key") as agent:
        server = SNMPServer(
            host="127.0.0.1",
            port=agent.port,
            user="agent-user",
            plug=1,
            auth_protocol=driver_auth,
            auth_key="correct-key",
        )
        await server.on()

    assert len(agent.requests) == 1


async def test_wrong_auth_key_rejected():
    with SnmpTestAgent(auth_protocol=config.USM_AUTH_HMAC96_MD5, auth_key="correct-key") as agent:
        server = SNMPServer(
            host="127.0.0.1",
            port=agent.port,
            user="agent-user",
            plug=1,
            auth_protocol=AuthProtocol.MD5,
            auth_key="wrong-key",
            timeout=1.0,
        )
        with pytest.raises(SNMPError):
            await server.on()

    assert agent.requests == []


@pytest.mark.parametrize(
    ("driver_priv", "usm_priv"),
    [
        (PrivProtocol.DES, config.USM_PRIV_CBC56_DES),
        (PrivProtocol.AES, config.USM_PRIV_CFB128_AES),
    ],
)
async def test_auth_priv(driver_priv, usm_priv):
    with SnmpTestAgent(
        auth_protocol=config.USM_AUTH_HMAC96_SHA,
        auth_key="auth-key-123",
        priv_protocol=usm_priv,
        priv_key="priv-key-123",
    ) as agent:
        server = SNMPServer(
            host="127.0.0.1",
            port=agent.port,
            user="agent-user",
            plug=1,
            auth_protocol=AuthProtocol.SHA,
            auth_key="auth-key-123",
            priv_protocol=driver_priv,
            priv_key="priv-key-123",
        )
        await server.on()

    assert len(agent.requests) == 1


async def test_agent_error_status_propagates():
    # noSuchName (2) on the first varbind
    with SnmpTestAgent(error_status=2, error_index=1) as agent:
        server = SNMPServer(host="127.0.0.1", port=agent.port, user="agent-user", plug=1)
        with pytest.raises(SNMPError, match="SNMP error: noSuchName at 1.3.6.1.4.1.13742"):
            await server.on()

    assert len(agent.requests) == 1


async def test_no_response_times_out():
    with _blackhole_port() as port:
        server = SNMPServer(host="127.0.0.1", port=port, user="agent-user", plug=1, timeout=1.0)
        start = time.monotonic()
        with pytest.raises(SNMPError, match="timed out"):
            await server.on()
        elapsed = time.monotonic() - start

    assert elapsed >= 0.8


@pytest.mark.parametrize(
    ("version", "message_model"),
    [(SNMPVersion.V1, 0), (SNMPVersion.V2C, 1)],
)
async def test_community(version, message_model):
    with SnmpTestAgent(community="lab-write") as agent:
        server = SNMPServer(
            host="127.0.0.1", port=agent.port, plug=8, version=version, community="lab-write"
        )
        await server.on()
        await server.off()

    assert agent.message_models == [message_model, message_model]
    assert [value for request in agent.requests for _oid, value in request] == [1, 0]


async def test_v3_still_default():
    with SnmpTestAgent(community="lab-write") as agent:
        server = SNMPServer(host="127.0.0.1", port=agent.port, user="agent-user", plug=1)
        await server.on()

    assert agent.message_models == [3]


@pytest.mark.parametrize("version", [SNMPVersion.V1, SNMPVersion.V2C])
async def test_wrong_community_times_out(version):
    with SnmpTestAgent(community="lab-write") as agent:
        server = SNMPServer(
            host="127.0.0.1",
            port=agent.port,
            plug=1,
            version=version,
            community="guess",
            timeout=1.0,
        )
        with pytest.raises(SNMPError, match="timed out"):
            await server.on()

    assert agent.requests == []


def test_client_community_via_serve():
    with SnmpTestAgent(community="lab-write") as agent:
        server = SNMPServer(host="127.0.0.1", port=agent.port, plug=7, version=SNMPVersion.V1, community="lab-write")
        with serve(server) as client:
            client.on()
            client.off()

    assert agent.message_models == [0, 0]
    assert agent.requests[0] == [((1, 3, 6, 1, 4, 1, 13742, 6, 4, 1, 2, 1, 2, 1, 7), 1)]


def test_unresolvable_host_raises():
    with pytest.raises(SNMPError, match="Failed to resolve hostname"):
        SNMPServer(host="jumpstarter.invalid", user="agent-user", plug=1)


def test_client_on_off_via_serve():
    with SnmpTestAgent() as agent:
        server = SNMPServer(host="127.0.0.1", port=agent.port, user="agent-user", plug=3)
        with serve(server) as client:
            client.on()
            client.off()

    values = [value for request in agent.requests for _oid, value in request]
    assert values == [1, 0]
