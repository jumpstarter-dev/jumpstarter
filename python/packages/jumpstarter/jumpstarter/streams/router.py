import contextlib
import logging

# grpc.aio signals a write or read on a finished call with asyncio's InvalidStateError.
from asyncio import InvalidStateError  # noqa: TID251
from dataclasses import dataclass, field
from typing import Any

import grpc
import grpc.aio
from anyio import (
    BrokenResourceError,
    EndOfStream,
)
from anyio.abc import ObjectStream
from jumpstarter_protocol import router_pb2

from jumpstarter.streams.common import PeerGoneError

logger = logging.getLogger(__name__)

# How a relayed stream ends when nothing on this side failed. The router ends a
# survivor whose peer left (CANCELLED, or OK for the peer that was waiting), a
# stream whose peer never arrived before its token expired (DEADLINE_EXCEEDED),
# and one whose peer left while pairing (ABORTED); an exporter session aborts a
# driver stream it closes (ABORTED).
_PEER_GONE_CODES = frozenset(
    {grpc.StatusCode.OK, grpc.StatusCode.CANCELLED, grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.ABORTED}
)


@dataclass(kw_only=True, slots=True)
class RouterStream(ObjectStream[bytes]):
    context: grpc.aio.StreamStreamCall | Any  # grpc._cython.cygrpc._ServicerContext
    require_goaway: bool = False
    """End cleanly only on a GOAWAY frame.

    A peer that finishes sends GOAWAY (see send_eof). When the call is cancelled or
    its transport is lost instead, grpc.aio's servicer read() returns a bare EOF;
    with this set, that raises BrokenResourceError rather than EndOfStream.
    """
    cls: type = field(init=False)

    def __post_init__(self):
        match self.context:
            case grpc.aio.StreamStreamCall():
                self.cls = router_pb2.StreamRequest
            case grpc._cython.cygrpc._ServicerContext():  # type: ignore[attr-defined]  # ty: ignore[possibly-missing-submodule]
                self.cls = router_pb2.StreamResponse
            case _:
                raise ValueError(f"RouterStream: invalid context type: {type(self.context)}")

    async def _broken(self, error: grpc.aio.AioRpcError | InvalidStateError) -> BrokenResourceError:
        """Describe why the call is unusable, from its final status when it has one."""
        if isinstance(error, grpc.aio.AioRpcError):
            code, details = error.code(), error.details()
        elif isinstance(self.context, grpc.aio.StreamStreamCall) and self.context.done():
            # grpc.aio reports a write or read after the call ended as InvalidStateError
            code, details = await self.context.code(), await self.context.details()
        else:
            return BrokenResourceError(str(error))
        error_type = PeerGoneError if code in _PEER_GONE_CODES else BrokenResourceError
        return error_type(f"{code.name}: {details}" if details else code.name)

    async def send(self, item: bytes) -> None:
        try:
            await self.context.write(self.cls(payload=item))
        except (grpc.aio.AioRpcError, InvalidStateError) as e:
            raise await self._broken(e) from e

    async def receive(self) -> bytes:
        try:
            frame = await self.context.read()
        except (grpc.aio.AioRpcError, InvalidStateError) as e:
            raise await self._broken(e) from e

        # Reference: https://grpc.github.io/grpc/python/grpc_asyncio.html#grpc.aio.StreamStreamCall.read
        if frame == grpc.aio.EOF:
            if self.require_goaway:
                raise BrokenResourceError("stream ended without GOAWAY")
            raise EndOfStream

        match frame.frame_type:
            case router_pb2.FRAME_TYPE_DATA:
                return frame.payload
            case router_pb2.FRAME_TYPE_GOAWAY:
                raise EndOfStream
            case router_pb2.FRAME_TYPE_PING:
                pass
            case _:
                logger.debug(f"RouterStream: unrecognized frame ignored: {frame}")

        return b""

    async def send_eof(self):
        with contextlib.suppress(grpc.aio.AioRpcError, InvalidStateError):
            await self.context.write(self.cls(frame_type=router_pb2.FRAME_TYPE_GOAWAY))
            if isinstance(self.context, grpc.aio.StreamStreamCall):
                await self.context.done_writing()

    async def aclose(self):
        with contextlib.suppress(grpc.aio.AioRpcError, InvalidStateError):
            await self.send_eof()
            if isinstance(self.context, grpc._cython.cygrpc._ServicerContext):  # type: ignore[attr-defined]  # ty: ignore[possibly-missing-submodule]
                await self.context.abort(grpc.StatusCode.ABORTED, "RouterStream: aclose")
