"""Test-only helpers for client code (not part of the public API)."""

import base64
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address
from types import SimpleNamespace

import grpc
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jumpstarter_protocol import jumpstarter_pb2

from jumpstarter.config.tls import TLSConfigV1Alpha1

Dial = Callable[[jumpstarter_pb2.DialRequest, grpc.aio.ServicerContext], Awaitable[jumpstarter_pb2.DialResponse]]


@asynccontextmanager
async def recording_controller(dial: Dial):
    """A TLS controller that records the bearer token of every Dial, per lease, and answers it with *dial*.

    Yields its endpoint, a TLS config that trusts it, and the tokens recorded so
    far, as a list per lease name.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([]))
        .issuer_name(x509.Name([]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(tz=UTC) - timedelta(minutes=1))
        .not_valid_after(datetime.now(tz=UTC) + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(IPv4Address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    tokens: dict[str, list[str]] = {}

    async def record_dial(request, context):
        authorization = dict(context.invocation_metadata())["authorization"]
        tokens.setdefault(request.lease_name, []).append(authorization.removeprefix("Bearer "))
        return await dial(request, context)

    class _Controller(grpc.GenericRpcHandler):
        def service(self, handler_call_details):
            if handler_call_details.method != "/jumpstarter.v1.ControllerService/Dial":
                return None  # UNIMPLEMENTED
            return grpc.unary_unary_rpc_method_handler(
                record_dial,
                request_deserializer=jumpstarter_pb2.DialRequest.FromString,
                response_serializer=jumpstarter_pb2.DialResponse.SerializeToString,
            )

    server = grpc.aio.server()
    server.add_generic_rpc_handlers((_Controller(),))
    port = server.add_secure_port("127.0.0.1:0", grpc.ssl_server_credentials([(key_pem, cert_pem)]))
    await server.start()
    try:
        yield SimpleNamespace(
            endpoint=f"127.0.0.1:{port}",
            tls=TLSConfigV1Alpha1(ca=base64.b64encode(cert_pem).decode()),
            tokens=tokens,
        )
    finally:
        await server.stop(grace=None)
