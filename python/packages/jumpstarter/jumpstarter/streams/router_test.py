import logging
from unittest.mock import AsyncMock, MagicMock

import grpc.aio
import pytest
from anyio import BrokenResourceError, create_memory_object_stream, fail_after, sleep_forever

from jumpstarter.streams.common import PeerGoneError, copy_stream
from jumpstarter.streams.router import InvalidStateError, RouterStream


def _finished_call(code=grpc.StatusCode.CANCELLED, details="context canceled"):
    call = MagicMock(spec=grpc.aio.StreamStreamCall)
    error = InvalidStateError("RPC already finished")
    call.write = AsyncMock(side_effect=error)
    call.read = AsyncMock(side_effect=error)
    call.done_writing = AsyncMock(side_effect=error)
    call.done.return_value = True
    call.code = AsyncMock(return_value=code)
    call.details = AsyncMock(return_value=details)
    return call


@pytest.mark.anyio
async def test_send_on_a_finished_call_is_a_broken_resource():
    stream = RouterStream(context=_finished_call())

    with pytest.raises(BrokenResourceError):
        await stream.send(b"payload")


@pytest.mark.anyio
async def test_receive_on_a_finished_call_is_a_broken_resource():
    stream = RouterStream(context=_finished_call())

    with pytest.raises(BrokenResourceError):
        await stream.receive()


@pytest.mark.anyio
async def test_closing_a_finished_call_is_quiet():
    stream = RouterStream(context=_finished_call())

    await stream.send_eof()
    await stream.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "level"),
    [
        (grpc.StatusCode.CANCELLED, logging.INFO),  # the router's survivor after its peer left
        (grpc.StatusCode.DEADLINE_EXCEEDED, logging.INFO),  # no peer arrived before the token expired
        (grpc.StatusCode.ABORTED, logging.INFO),  # peer left while pairing, or a session closed a driver stream
        (grpc.StatusCode.UNAVAILABLE, logging.WARNING),
        (grpc.StatusCode.UNAUTHENTICATED, logging.WARNING),
    ],
)
async def test_copying_from_a_failed_call_logs_its_status(caplog, code, level):
    call = MagicMock(spec=grpc.aio.StreamStreamCall)
    call.read = AsyncMock(side_effect=grpc.aio.AioRpcError(code, grpc.aio.Metadata(), grpc.aio.Metadata(), "why"))
    dst, _ = create_memory_object_stream[bytes](1)

    with caplog.at_level(logging.DEBUG, logger="jumpstarter.streams.common"):
        assert await copy_stream(dst, RouterStream(context=call)) is False

    (record,) = [r for r in caplog.records if r.name == "jumpstarter.streams.common" and r.levelno >= logging.INFO]
    assert record.levelno == level
    assert record.getMessage().endswith(f"{code.name}: why")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "details", "error_type", "message"),
    [
        # The router ends the waiting peer's call with OK once its pair is torn down
        (grpc.StatusCode.OK, "", PeerGoneError, "OK"),
        (
            grpc.StatusCode.DEADLINE_EXCEEDED,
            "router token expired before the other side connected",
            PeerGoneError,
            "DEADLINE_EXCEEDED: router token expired before the other side connected",
        ),
        (
            grpc.StatusCode.UNAVAILABLE,
            "transport is closing",
            BrokenResourceError,
            "UNAVAILABLE: transport is closing",
        ),
    ],
)
async def test_send_on_a_finished_call_reports_how_it_ended(code, details, error_type, message):
    """grpc.aio rejects a write after the call ended without saying why; the call's final status does."""
    call = _finished_call(code, details)

    with pytest.raises(BrokenResourceError) as excinfo:
        await RouterStream(context=call).send(b"payload")

    assert type(excinfo.value) is error_type
    assert str(excinfo.value) == message


@pytest.mark.anyio
async def test_send_on_an_unfinished_call_preserves_invalid_state_message():
    """Writing after done_writing() raises InvalidStateError while open; don't hang awaiting status."""
    call = MagicMock(spec=grpc.aio.StreamStreamCall)
    call.write = AsyncMock(side_effect=InvalidStateError("Cannot invoke RPC: already half-closed"))
    call.done.return_value = False
    # On a real open StreamStreamCall, code() and details() block until the RPC finishes.
    call.code = AsyncMock(side_effect=sleep_forever)
    call.details = AsyncMock(side_effect=sleep_forever)

    with fail_after(1), pytest.raises(BrokenResourceError) as excinfo:
        await RouterStream(context=call).send(b"payload")

    assert type(excinfo.value) is BrokenResourceError
    assert str(excinfo.value) == "Cannot invoke RPC: already half-closed"
