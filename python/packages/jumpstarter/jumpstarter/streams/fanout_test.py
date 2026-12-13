from __future__ import annotations

import asyncio  # noqa: TID251
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from unittest.mock import AsyncMock

import anyio
import pytest
from anyio import (
    BrokenResourceError,
    ClosedResourceError,
    EndOfStream,
    create_memory_object_stream,
    create_task_group,
)
from anyio.abc import ObjectStream
from anyio.lowlevel import checkpoint
from anyio.streams.stapled import StapledObjectStream
from anyio.to_thread import run_sync as run_sync_in_worker

from . import fanout as fanout_module
from .common import create_memory_stream
from .fanout import (
    ClientBuffer,
    ExclusiveSessionActive,
    FanOutStreamMixin,
    ReadOnlyStreamError,
    SourceClosed,
    SourceClosing,
    SourceOpen,
    SourceReopening,
    StreamFanOut,
    WriteTokenRevokedError,
)
from jumpstarter.driver import Driver


@pytest.fixture
async def running():
    async with AsyncExitStack() as stack:

        async def enter(fanout: StreamFanOut) -> StreamFanOut:
            return await stack.enter_async_context(fanout.running())

        yield enter


async def _until(fanout: StreamFanOut, phase: type) -> None:
    with anyio.fail_after(1):
        await fanout._when(lambda: isinstance(fanout._phase, phase))


def _set_source(fanout: StreamFanOut, source: ObjectStream[bytes] | None) -> None:
    """Fake an outage (None) or a reconnect to source without involving the reader."""
    fanout._phase = SourceReopening() if source is None else SourceOpen(source)


class TestClientBuffer:

    @pytest.mark.anyio
    async def test_pull_blocks_until_data(self):
        buf = ClientBuffer(max_bytes=1024)

        async with create_task_group() as tg:
            result = []

            async def puller():
                result.append(await buf.pull())

            tg.start_soon(puller)
            await anyio.sleep(0.01)
            assert result == []
            buf.push(b"data")
            await anyio.sleep(0.01)
            assert result == [b"data"]

    @pytest.mark.anyio
    async def test_pull_drains_before_the_end(self):
        buf = ClientBuffer(max_bytes=1024)
        buf.push(b"data")
        buf.close()
        assert await buf.pull() == b"data"
        with pytest.raises(EndOfStream):
            await buf.pull()

    @pytest.mark.anyio
    async def test_drop_marker_on_resume(self):
        buf = ClientBuffer(max_bytes=10)
        buf.push(b"aaaaa")
        buf.push(b"bbbbb")
        buf.push(b"cc")  # drops "aaaaa"
        data = await buf.pull()
        assert b"bytes dropped" in data

    @pytest.mark.anyio
    async def test_byte_bounded_not_item_bounded(self):
        buf = ClientBuffer(max_bytes=100)
        buf.push(b"x" * 60)
        buf.push(b"y" * 60)  # should trigger drop of first
        assert await buf.pull() == b"\r\n[60 bytes dropped]\r\n" + b"y" * 60


class TestStreamFanOut:
    @pytest.mark.anyio
    async def test_exclusive_basic(self, running):
        a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive() as stream:
            await a_tx.send(b"hello")
            await anyio.sleep(0.05)
            data = await stream.receive()
            assert b"hello" in data

    @pytest.mark.anyio
    async def test_second_exclusive_raises(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive():
            with pytest.raises(ExclusiveSessionActive):
                async with fanout.attach_exclusive():
                    pass

    @pytest.mark.anyio
    async def test_observer_receives_same_data(self, running):
        a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive() as primary, fanout.attach_observer() as observer:
            await a_tx.send(b"shared data")
            await anyio.sleep(0.05)
            primary_data = await primary.receive()
            observer_data = await observer.receive()
            assert b"shared data" in primary_data
            assert b"shared data" in observer_data

    @pytest.mark.anyio
    async def test_observer_send_raises(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive(), fanout.attach_observer() as observer:
            with pytest.raises(ReadOnlyStreamError):
                await observer.send(b"should fail")

    @pytest.mark.anyio
    async def test_primary_close_frees_token(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=True))

        async with fanout.attach_exclusive():
            pass
        # token released, should be claimable again
        async with fanout.attach_exclusive():
            assert fanout.status()["write_token_held"]

    @pytest.mark.anyio
    async def test_observer_before_exclusive(self, running):
        a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=True))

        async with fanout.attach_observer() as observer:
            await a_tx.send(b"before exclusive")
            await anyio.sleep(0.05)
            data = await observer.receive()
            assert b"before exclusive" in data

    @pytest.mark.anyio
    async def test_release_write_token(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive() as stream:
            fanout.release_write_token()
            with pytest.raises(WriteTokenRevokedError):
                await stream.send(b"should fail")

    @pytest.mark.anyio
    async def test_scrollback_replay(self, running):
        a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=True))

        async with fanout.attach_exclusive() as primary:
            await a_tx.send(b"history line 1\n")
            await a_tx.send(b"history line 2\n")
            await anyio.sleep(0.05)
            # drain primary
            await primary.receive()
            await primary.receive()

            # now attach observer — should get scrollback
            async with fanout.attach_observer() as observer:
                data = await observer.receive()
                assert b"history" in data

    @pytest.mark.anyio
    async def test_last_detach_clears_scrollback_before_next_observer(self, running):
        sources = []

        @asynccontextmanager
        async def factory():
            tx, rx = create_memory_object_stream[bytes](32)
            sink, _ = create_memory_object_stream[bytes](32)
            sources.append(tx)
            yield StapledObjectStream(sink, rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))
        async with fanout.attach_observer() as first:
            await sources[-1].send(b"old output")
            with anyio.fail_after(1):
                assert await first.receive() == b"old output"

        sources[-1].send_nowait(b"late output")  # Read after the last client left, while the source closes.
        await _until(fanout, SourceClosed)
        assert fanout.status()["scrollback_bytes"] == 0

        async with fanout.attach_observer() as second:
            await sources[-1].send(b"new output")
            with anyio.fail_after(1):
                assert await second.receive() == b"new output"

    @pytest.mark.anyio
    async def test_exclusive_session_active_message(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive():
            with pytest.raises(ExclusiveSessionActive) as exc_info:
                async with fanout.attach_exclusive():
                    pass

        assert "Console in use" in str(exc_info.value)

    @pytest.mark.anyio
    async def test_status(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive(), fanout.attach_observer():
            status = fanout.status()
            assert status["write_token_held"]
            assert "write_token_holder" not in status
            assert status["observer_count"] == 1
            assert status["total_clients"] == 2

    @pytest.mark.anyio
    @pytest.mark.parametrize("always_on", [False, True])
    async def test_exclusive_discards_offline_input_without_replay(self, running, always_on):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=always_on))

        with anyio.fail_after(2):
            async with fanout.attach_exclusive() as stream:
                source = fanout._source
                _set_source(fanout, None)
                await stream.send(b"discard this")
                await stream.send(b"and this")
                assert not stream._buffer._buf
                assert fanout.status()["write_token_held"]

                _set_source(fanout, source)
                await stream.send(b"after reconnect")
                assert await b_rx.receive() == b"after reconnect"
                assert not b_rx.statistics().current_buffer_used

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        ("source_connected", "change"), [(False, "reconnect"), (False, "revoke"), (True, "revoke")]
    )
    async def test_send_checks_state_after_checkpoint(self, running, monkeypatch, source_connected, change):
        source, device = create_memory_stream()

        @asynccontextmanager
        async def factory():
            async with source:
                yield source

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))
        with anyio.fail_after(2):
            async with fanout.attach_exclusive() as stream:
                if not source_connected:
                    _set_source(fanout, None)

                async def checkpoint_and_change_state():
                    await checkpoint()
                    if change == "reconnect":
                        _set_source(fanout, source)
                    else:
                        fanout.release_write_token()

                monkeypatch.setattr(fanout_module, "checkpoint", checkpoint_and_change_state)
                if change == "reconnect":
                    await stream.send(b"after reconnect")
                    assert await device.receive() == b"after reconnect"
                else:
                    with pytest.raises(WriteTokenRevokedError):
                        await stream.send(b"revoked input")
                    assert not device.receive_stream.statistics().current_buffer_used

    @pytest.mark.anyio
    @pytest.mark.parametrize("read_error", [EndOfStream, OSError, BrokenResourceError, ClosedResourceError])
    async def test_source_is_unavailable_before_teardown(self, running, monkeypatch, read_error):
        source, _device = create_memory_stream()
        replacement, new_device = create_memory_stream()
        fail_read = anyio.Event()
        closing = anyio.Event()
        allow_close = anyio.Event()
        opened = False

        async def receive():
            await fail_read.wait()
            raise read_error("source disconnected")

        monkeypatch.setattr(source, "receive", receive)
        send = AsyncMock(wraps=source.send)
        monkeypatch.setattr(source, "send", send)

        @asynccontextmanager
        async def factory():
            nonlocal opened
            if opened:
                async with replacement:
                    yield replacement
            else:
                opened = True
                async with source:
                    try:
                        yield source
                    finally:
                        closing.set()
                        await allow_close.wait()

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))
        try:
            with anyio.fail_after(2):
                async with fanout.attach_exclusive() as stream:
                    fail_read.set()
                    await closing.wait()
                    assert fanout._source is None
                    assert not fanout.status()["reader_running"]
                    await stream.send(b"during source teardown")
                    send.assert_not_awaited()

                    allow_close.set()
                    output = b""
                    while b"[reconnected]" not in output:
                        output += await stream.receive()
                    assert fanout._source is replacement
                    assert fanout.status()["write_token_held"]
                    await stream.send(b"after reconnect")
                    assert await new_device.receive() == b"after reconnect"
        finally:
            allow_close.set()

    @pytest.mark.anyio
    async def test_discarding_offline_input_is_cancellable(self, running):
        source, _device = create_memory_stream()

        @asynccontextmanager
        async def factory():
            async with source:
                yield source

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))
        async with fanout.attach_exclusive() as stream:
            _set_source(fanout, None)
            with anyio.CancelScope() as scope:
                scope.cancel()
                await stream.send(b"cancelled input")
                raise AssertionError("Discarding input must allow cancellation")
            assert scope.cancelled_caught
            assert not stream._buffer._buf

    @pytest.mark.anyio
    @pytest.mark.parametrize("error_type", [BrokenResourceError, ClosedResourceError])
    @pytest.mark.parametrize("source_replaced", [False, True])
    async def test_failed_source_write_is_not_retried(self, running, monkeypatch, error_type, source_replaced):
        source, device = create_memory_stream()
        replacement, new_device = create_memory_stream()

        @asynccontextmanager
        async def factory():
            async with source:
                yield source

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))
        original_send = source.send

        async def partial_write(data):
            await original_send(data[:3])
            if source_replaced:
                _set_source(fanout, replacement)
            raise error_type("source disconnected during write")

        send = AsyncMock(side_effect=partial_write)
        monkeypatch.setattr(source, "send", send)
        with anyio.fail_after(2):
            async with fanout.attach_exclusive() as stream:
                await stream.send(b"partially sent")
                assert await device.receive() == b"par"
                send.assert_awaited_once_with(b"partially sent")
                assert not device.receive_stream.statistics().current_buffer_used
                assert not new_device.receive_stream.statistics().current_buffer_used
                assert fanout.status()["write_token_held"]

                if source_replaced:
                    assert fanout._source is replacement
                    target = new_device
                else:
                    assert fanout._source is source
                    monkeypatch.setattr(source, "send", original_send)
                    target = device
                await stream.send(b"fresh input")
                assert await target.receive() == b"fresh input"

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "error_type",
        [
            OSError,
            TimeoutError,
            RuntimeError,
            ValueError,
            asyncio.InvalidStateError,
            asyncio.CancelledError,
        ],
    )
    @pytest.mark.parametrize("disconnect_during_write", [False, True])
    async def test_source_write_failure_propagates(self, running, monkeypatch, error_type, disconnect_during_write):
        source, _device = create_memory_stream()

        @asynccontextmanager
        async def factory():
            async with source:
                yield source

        error = error_type("source write failure")
        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async def fail(data):
            if disconnect_during_write:
                _set_source(fanout, None)
            raise error

        monkeypatch.setattr(source, "send", AsyncMock(side_effect=fail))
        async with fanout.attach_exclusive() as stream:
            with pytest.raises(error_type) as exc_info:
                await stream.send(b"input")
            assert exc_info.value is error
            assert not stream._buffer._buf

    @pytest.mark.anyio
    async def test_offline_writer_still_checks_token(self, running):
        source, _device = create_memory_stream()

        @asynccontextmanager
        async def factory():
            async with source:
                yield source

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))
        async with fanout.attach_exclusive() as stream:
            _set_source(fanout, None)
            fanout.release_write_token()
            with pytest.raises(WriteTokenRevokedError):
                await stream.send(b"must not be silently discarded")

    @pytest.mark.anyio
    async def test_send_eof_is_noop(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive() as stream:
            await stream.send_eof()

    @pytest.mark.anyio
    async def test_anext_raises_stop_on_close(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_observer() as stream:
            fanout.kick()
            assert [chunk async for chunk in stream] == []

    @pytest.mark.anyio
    async def test_observer_aclose_idempotent(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive(), fanout.attach_observer() as observer:
            await observer.aclose()
            await observer.aclose()

    @pytest.mark.anyio
    async def test_stream_aclose_wakes_pending_receive(self, running):
        fanout = await running(StreamFanOut(source_factory=_idle_source, always_on=False))
        ended = anyio.Event()

        async with fanout.attach_observer() as observer, create_task_group() as tg:

            async def reader():
                with pytest.raises(EndOfStream):
                    await observer.receive()
                ended.set()

            tg.start_soon(reader)
            await anyio.wait_all_tasks_blocked()
            await observer.aclose()
            with anyio.fail_after(1):
                await ended.wait()

    @pytest.mark.anyio
    async def test_scrollback_overflow_trims(self, running):
        a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive() as stream:
            await a_tx.send(b"a" * 40000)
            await a_tx.send(b"b" * 40000)
            assert await stream.receive() == b"a" * 40000
            assert await stream.receive() == b"b" * 40000
            assert fanout.status()["scrollback_bytes"] == 40000

    @pytest.mark.anyio
    async def test_exclusive_send_to_source(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))

        async with fanout.attach_exclusive() as stream:
            await stream.send(b"outbound")
            data = await b_rx.receive()
            assert data == b"outbound"

    @pytest.mark.anyio
    async def test_reconnect_broadcasts_message(self, running):
        _a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)
        call_count = 0

        @asynccontextmanager
        async def factory():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                err_tx, err_rx = create_memory_object_stream[bytes](1)
                stream = StapledObjectStream(err_tx, err_rx)
                await err_rx.aclose()
                yield stream
            else:
                yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))
        collected = bytearray()

        async with fanout.attach_observer() as obs:
            with anyio.fail_after(2.0):
                while b"reconnected" not in collected:
                    collected += await obs.receive()

        assert b"reconnected" in collected

    @pytest.mark.anyio
    async def test_unexpected_reader_failure_ends_clients_and_the_next_attach_restarts_it(self, running):
        opened = 0
        source, device = create_memory_stream()

        @asynccontextmanager
        async def factory():
            nonlocal opened
            opened += 1
            if opened == 1:
                raise RuntimeError("unexpected source failure")
            async with source:
                yield source

        fanout = await running(StreamFanOut(source_factory=factory))
        with anyio.fail_after(1):
            async with fanout.attach_exclusive() as ended:
                with pytest.raises(EndOfStream):
                    await ended.receive()
        assert fanout.status()["total_clients"] == 0
        assert not fanout.status()["write_token_held"]
        await anyio.wait_all_tasks_blocked()
        assert opened == 1

        async with fanout.attach_exclusive() as stream:
            await device.send(b"after restart")
            with anyio.fail_after(1):
                assert await stream.receive() == b"after restart"
        assert opened == 2

    @pytest.mark.anyio
    async def test_kick_keeps_reader_alive(self, running):
        a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _ = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        fanout = await running(StreamFanOut(source_factory=factory))
        async with fanout.attach_exclusive() as first:
            source = fanout._source

            fanout.kick()
            await anyio.wait_all_tasks_blocked()
            assert fanout._source is source
            with pytest.raises(EndOfStream):
                await first.receive()

            async with fanout.attach_exclusive() as replacement:
                await a_tx.send(b"after kick")
                with anyio.fail_after(1):
                    assert await replacement.receive() == b"after kick"

    @pytest.mark.anyio
    async def test_kick_closes_a_lazy_source_unless_a_client_attaches_first(self, running):
        """Closing a serial port may reset the board, so one client replacing another must not."""
        opened = 0

        @asynccontextmanager
        async def factory():
            nonlocal opened
            opened += 1
            async with _idle_source() as stream:
                yield stream

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False))
        async with fanout.attach_exclusive():
            fanout.kick()
            async with fanout.attach_exclusive():
                await anyio.wait_all_tasks_blocked()
                assert opened == 1
            # The kicked client has not left its attach context yet, but no longer counts.
            await _until(fanout, SourceClosed)


@asynccontextmanager
async def _idle_source():
    _tx, rx = create_memory_object_stream[bytes](32)
    sink, _ = create_memory_object_stream[bytes](32)
    yield StapledObjectStream(sink, rx)


class TestRunning:
    @pytest.mark.anyio
    async def test_attaching_outside_running_raises(self):
        fanout = StreamFanOut(source_factory=_idle_source)

        with pytest.raises(RuntimeError, match="not running"):
            async with fanout.attach_observer():
                pass

    @pytest.mark.anyio
    async def test_running_twice_raises(self):
        fanout = StreamFanOut(source_factory=_idle_source)

        async with fanout.running():
            with pytest.raises(RuntimeError, match="already running"):
                async with fanout.running():
                    pass

    @pytest.mark.parametrize("always_on", [False, True])
    def test_running_again_in_another_event_loop_starts_afresh(self, always_on):
        devices = []

        @asynccontextmanager
        async def factory():
            source, device = create_memory_stream()
            devices.append(device)
            async with source:
                yield source

        fanout = StreamFanOut(source_factory=factory, always_on=always_on)

        async def session(output: bytes) -> None:
            with anyio.fail_after(2):
                async with fanout.running():
                    await anyio.wait_all_tasks_blocked()  # Idle before the client comes, and after it left.
                    async with fanout.attach_observer() as observer:
                        await devices[-1].send(output)
                        assert await observer.receive() == output
                    await anyio.wait_all_tasks_blocked()

        anyio.run(session, b"first")
        anyio.run(session, b"second")

    @pytest.mark.anyio
    async def test_leaving_running_closes_the_source_and_wakes_clients(self):
        closed = anyio.Event()

        @asynccontextmanager
        async def source_with_async_close():
            async with _idle_source() as stream:
                try:
                    yield stream
                finally:
                    await checkpoint()
                    closed.set()

        fanout = StreamFanOut(source_factory=source_with_async_close)
        async with fanout.running():
            attachment = fanout.attach_observer()
            stream = await attachment.__aenter__()

        assert closed.is_set()
        with pytest.raises(EndOfStream):
            await stream.receive()
        await attachment.__aexit__(None, None, None)

    @pytest.mark.anyio
    async def test_a_source_holding_a_cancel_scope_closes_when_running_ends(self):
        closed = anyio.Event()

        @asynccontextmanager
        async def source_in_a_cancel_scope():
            with anyio.CancelScope():
                async with _idle_source() as stream:
                    yield stream
            closed.set()

        fanout = StreamFanOut(source_factory=source_in_a_cancel_scope)
        async with fanout.running(), fanout.attach_observer():
            pass

        assert closed.is_set()

    @pytest.mark.anyio
    async def test_a_source_holding_a_cancel_scope_closes_when_it_ends(self, running):
        closed = anyio.Event()

        @asynccontextmanager
        async def ending_source_in_a_cancel_scope():
            with anyio.CancelScope():
                tx, rx = create_memory_object_stream[bytes](32)
                tx.close()
                sink, _ = create_memory_object_stream[bytes](32)
                yield StapledObjectStream(sink, rx)
            closed.set()

        fanout = await running(StreamFanOut(source_factory=ending_source_in_a_cancel_scope))
        async with fanout.attach_observer():
            with anyio.fail_after(1):
                await closed.wait()

    @pytest.mark.anyio
    async def test_a_detach_in_a_cancelled_scope_still_releases_the_client(self, running):
        fanout = await running(StreamFanOut(source_factory=_idle_source))

        with anyio.CancelScope() as scope:
            async with fanout.attach_exclusive():
                scope.cancel()
                await checkpoint()

        status = fanout.status()
        assert status["total_clients"] == 0
        assert not status["write_token_held"]

    @pytest.mark.anyio
    async def test_a_source_is_not_reopened_while_it_is_still_closing(self, running, monkeypatch):
        """However long the source takes to close, the next client waits for it, and for the next open."""
        monkeypatch.setattr(fanout_module, "_SOURCE_CLOSE_TIMEOUT", 0.05)
        open_sources = []
        overlapped = []

        @asynccontextmanager
        async def slow_closing_source():
            overlapped.append(bool(open_sources))
            open_sources.append(object())
            try:
                async with _idle_source() as stream:
                    yield stream
            finally:
                # A close that blocks in a thread cannot be cancelled by the teardown deadline.
                await run_sync_in_worker(time.sleep, 0.3)
                open_sources.pop()

        fanout = await running(StreamFanOut(source_factory=slow_closing_source, always_on=False))
        with anyio.fail_after(2):
            async with fanout.attach_observer():
                pass
            await _until(fanout, SourceClosing)
            async with fanout.attach_observer():
                assert isinstance(fanout._phase, SourceOpen)
        assert overlapped == [False, False]

    @pytest.mark.anyio
    async def test_attaching_during_an_outage_does_not_wait_for_the_source(self, running):
        source, device = create_memory_stream()
        opened = False

        @asynccontextmanager
        async def factory():
            nonlocal opened
            if opened:
                raise OSError("device gone")
            opened = True
            async with source:
                yield source

        fanout = await running(StreamFanOut(source_factory=factory, always_on=False, source_ready_timeout=0.1))
        with anyio.fail_after(1):
            async with fanout.attach_exclusive():
                await device.aclose()
                await _until(fanout, SourceReopening)
                async with fanout.attach_observer():
                    pass

    @pytest.mark.anyio
    @pytest.mark.parametrize("close", ["hangs", "fails"])
    async def test_a_self_held_source_stays_closed_however_its_close_goes_wrong(self, running, monkeypatch, close):
        monkeypatch.setattr(fanout_module, "_SOURCE_CLOSE_TIMEOUT", 0.05)
        opened = []

        @asynccontextmanager
        async def factory():
            source, device = create_memory_stream()
            opened.append(device)
            async with source:
                try:
                    yield _SelfHolding(source, fanout, "powered off")
                finally:
                    if len(opened) == 1:
                        if close == "fails":
                            raise OSError("close failed")
                        await anyio.sleep(10)

        fanout = await running(StreamFanOut(factory, always_on=False))
        with anyio.fail_after(2):
            async with fanout.attach_observer() as observer:
                await opened[0].send(b"gone")
                await _until(fanout, SourceClosed)
                await anyio.sleep(0.25)  # Past reconnect backoff.
                assert len(opened) == 1
                fanout.unhold("powered off")
                while len(opened) < 2:
                    await anyio.sleep(0.01)
                await opened[1].send(b"back")
                assert await observer.receive() == b"back"  # Clients hear nothing of the close.

    @pytest.mark.anyio
    async def test_attached_detaches_when_task_cancelled(self, running):
        """Task.cancel() hitting _attached()'s finally must still release the write token."""
        fanout = await running(StreamFanOut(source_factory=_idle_source, always_on=False))
        attached = anyio.Event()

        async def client():
            async with fanout.attach_exclusive():
                attached.set()
                await anyio.sleep_forever()

        with anyio.fail_after(2):
            handler = asyncio.ensure_future(client())  # noqa: TID251 - native task, as gRPC runs a handler
            await attached.wait()
            while not handler.done():  # gRPC may cancel it at every await.
                handler.cancel()
                await checkpoint()
            with pytest.raises(asyncio.CancelledError):
                await handler
        assert not fanout.status()["write_token_held"]
        assert fanout.status()["total_clients"] == 0

    @pytest.mark.anyio
    async def test_source_close_timeout_preserves_unexpected_error(self, running, monkeypatch):
        """A timed-out close must not swallow an unexpected reader failure."""
        monkeypatch.setattr(fanout_module, "_SOURCE_CLOSE_TIMEOUT", 0.05)
        fail = anyio.Event()

        @asynccontextmanager
        async def factory():
            source, _device = create_memory_stream()

            async def failing_receive():
                await fail.wait()
                raise RuntimeError("boom")

            monkeypatch.setattr(source, "receive", failing_receive)
            async with source:
                try:
                    yield source
                finally:
                    await anyio.sleep(10)

        fanout = await running(StreamFanOut(factory, always_on=False))
        with anyio.fail_after(2):
            async with fanout.attach_observer() as stream:
                fail.set()
                with pytest.raises(EndOfStream):
                    await stream.receive()
        await _until(fanout, SourceClosed)


class TestHold:
    @staticmethod
    def _counting_factory(opened: list, closed: list):
        @asynccontextmanager
        async def factory():
            source, device = create_memory_stream()
            opened.append(device)
            async with source:
                try:
                    yield source
                finally:
                    await anyio.sleep(0.02)  # wait_closed() must wait for this.
                    closed.append(device)

        return factory

    @pytest.mark.anyio
    @pytest.mark.parametrize("always_on", [False, True])
    async def test_hold_closes_the_source_until_every_reason_is_lifted(self, running, always_on):
        opened, closed = [], []
        fanout = await running(StreamFanOut(self._counting_factory(opened, closed), always_on=always_on))
        with anyio.fail_after(2):
            async with fanout.attach_exclusive() as writer, fanout.attach_observer() as observer:
                fanout.hold("released")
                fanout.hold("powered off")
                await fanout.wait_closed()
                assert closed == opened == [opened[0]]
                await writer.send(b"typed while held")

                fanout.unhold("released")
                assert len(opened) == 1
                fanout.unhold("powered off")
                while len(opened) < 2:
                    await anyio.sleep(0.01)
                device = opened[1]
                await writer.send(b"typed after")
                assert await device.receive() == b"typed after"
                await device.send(b"output")
                # Holding is not an outage: no disconnect or reconnect markers.
                assert await writer.receive() == b"output"
                assert await observer.receive() == b"output"
                assert opened[0].receive_stream.statistics().current_buffer_used == 0

    @pytest.mark.anyio
    async def test_attaching_while_held_does_not_wait_for_the_source(self, running):
        opened, closed = [], []
        fanout = await running(
            StreamFanOut(self._counting_factory(opened, closed), always_on=False, source_ready_timeout=0.1)
        )
        fanout.hold("released")
        with anyio.fail_after(1):
            async with fanout.attach_exclusive() as writer:
                await writer.send(b"discarded")
                assert opened == []
                fanout.unhold("released")
                while not opened:
                    await anyio.sleep(0.01)
                await opened[0].send(b"after acquire")
                assert await writer.receive() == b"after acquire"

    @pytest.mark.anyio
    async def test_a_source_can_hold_itself_closed(self, running):
        """A source that knows it is gone closes into a hold: no outage, no reopen until unhold."""
        opened, closed = [], []
        counting = self._counting_factory(opened, closed)

        @asynccontextmanager
        async def factory():
            async with counting() as source:
                yield _SelfHolding(source, fanout, "powered off")

        fanout = await running(StreamFanOut(factory, always_on=False))
        with anyio.fail_after(2):
            async with fanout.attach_exclusive() as writer:
                await opened[0].send(b"gone")
                while not closed:
                    await anyio.sleep(0.01)
                await writer.send(b"discarded")
                fanout.unhold("released")  # Lifting another reason changes nothing.
                await anyio.sleep(0.3)  # Past the reconnect backoff.
                assert len(opened) == 1
                fanout.unhold("powered off")
                while len(opened) < 2:
                    await anyio.sleep(0.01)
                await opened[1].send(b"back")
                # Holding itself is not an outage: no disconnect or reconnect markers.
                assert await writer.receive() == b"back"

    @pytest.mark.anyio
    @pytest.mark.parametrize("close_fails", [False, True])
    async def test_unhold_while_a_held_source_is_closing_reopens_it(self, running, close_fails):
        """The unhold() must not be lost, nor leave another holder waiting for a close that has passed."""
        opened = []
        closing, allow_close = anyio.Event(), anyio.Event()

        @asynccontextmanager
        async def factory():
            source, device = create_memory_stream()
            opened.append(device)
            async with source:
                try:
                    yield _SelfHolding(source, fanout, "powered off")
                finally:
                    if len(opened) == 1:
                        closing.set()
                        await allow_close.wait()
                        if close_fails:
                            raise OSError("close failed")

        fanout = await running(StreamFanOut(factory, always_on=False))
        try:
            with anyio.fail_after(2):
                async with fanout.attach_exclusive() as writer, create_task_group() as holders:
                    await opened[0].send(b"gone")
                    await closing.wait()
                    holders.start_soon(fanout.wait_closed)
                    await anyio.wait_all_tasks_blocked()
                    fanout.unhold("powered off")
                    allow_close.set()
                    while len(opened) < 2:
                        await anyio.sleep(0.01)
                    await opened[1].send(b"reopened")
                    assert await writer.receive() == b"reopened"  # Clients hear nothing of the close.
        finally:
            allow_close.set()

    @pytest.mark.anyio
    async def test_held_unholds_when_task_cancelled(self, running):
        """Task.cancel() hitting held()'s finally must not leak the hold."""
        opened, closed = [], []
        fanout = await running(StreamFanOut(self._counting_factory(opened, closed), always_on=False))
        inside = anyio.Event()

        async def lend():
            async with fanout.held():
                inside.set()
                await anyio.sleep_forever()

        with anyio.fail_after(2):
            async with fanout.attach_observer():
                handler = asyncio.ensure_future(lend())  # noqa: TID251 - native task, as gRPC runs a handler
                await inside.wait()
                while not handler.done():  # gRPC may cancel it at every await.
                    handler.cancel()
                    await checkpoint()
                with pytest.raises(asyncio.CancelledError):
                    await handler
                while len(opened) < 2:
                    await anyio.sleep(0.01)
                assert not fanout._holds

    @pytest.mark.anyio
    async def test_a_held_block_is_lifted_only_by_leaving_it(self, running):
        opened, closed = [], []
        fanout = await running(StreamFanOut(self._counting_factory(opened, closed), always_on=True))
        with anyio.fail_after(2):
            async with fanout.attach_observer():
                async with fanout.held():
                    async with fanout.held():
                        pass
                    fanout.hold("released")
                    fanout.unhold("released")
                    await anyio.sleep(0.3)  # Past the reconnect backoff.
                    assert len(opened) == 1
                while len(opened) < 2:
                    await anyio.sleep(0.01)

    @pytest.mark.anyio
    async def test_a_held_block_cancelled_while_the_source_closes_reopens_it_once_closed(self, running):
        """gRPC cancels a handler with Task.cancel(), which a shield does not stop."""
        opened, closed = [], []
        closing, may_close = anyio.Event(), anyio.Event()

        @asynccontextmanager
        async def factory():
            source, device = create_memory_stream()
            opened.append(device)
            async with source:
                try:
                    yield source
                finally:
                    closing.set()
                    with anyio.CancelScope(shield=True):
                        await may_close.wait()
                    closed.append(device)

        async def lend():
            async with fanout.held():
                await anyio.sleep_forever()

        fanout = await running(StreamFanOut(factory, always_on=False))
        with anyio.fail_after(2):
            async with fanout.attach_observer():
                handler = asyncio.ensure_future(lend())  # noqa: TID251 - a native task, as gRPC runs a handler
                try:
                    await closing.wait()
                    handler.cancel()
                    await anyio.sleep(0.05)  # The cancel lands while the source is still closing.
                finally:
                    handler.cancel()
                    may_close.set()  # Else a failure here leaves the source's close, and the test, hanging.
                while len(opened) < 2:
                    await anyio.sleep(0.01)
                assert closed == [opened[0]]
                assert handler.cancelled()

    @pytest.mark.anyio
    async def test_an_always_on_source_reopens_after_a_hold_with_no_client_attached(self, running):
        opened, closed = [], []
        fanout = await running(StreamFanOut(self._counting_factory(opened, closed), always_on=True))
        with anyio.fail_after(1):
            async with fanout.attach_observer():
                pass
            fanout.hold("released")
            await fanout.wait_closed()
            fanout.unhold("released")
            while len(opened) < 2:
                await anyio.sleep(0.01)
            await opened[1].send(b"captured with nobody attached")
            async with fanout.attach_observer() as late:
                assert await late.receive() == b"captured with nobody attached"


@dataclass(eq=False)
class _SelfHolding(ObjectStream[bytes]):
    """Forwards a stream until it reads b"gone", then holds itself closed for ``reason``."""

    stream: ObjectStream[bytes]
    fanout: StreamFanOut
    reason: str

    async def receive(self) -> bytes:
        data = await self.stream.receive()
        if data == b"gone":
            self.fanout.hold(self.reason)
            raise EndOfStream
        return data

    async def send(self, item: bytes) -> None:
        await self.stream.send(item)

    async def send_eof(self) -> None:
        pass

    async def aclose(self) -> None:
        await self.stream.aclose()


def _console_driver(factory, **kwargs) -> FanOutStreamMixin:
    @dataclass(kw_only=True)
    class Console(FanOutStreamMixin, Driver):
        @classmethod
        def client(cls) -> str:
            return "jumpstarter_driver_pyserial.client.PySerialClient"

        def __post_init__(self):
            super().__post_init__()
            self._fanout = StreamFanOut(factory)

    return Console(**kwargs)


class TestFanOutStreamMixin:
    @pytest.mark.anyio
    @pytest.mark.parametrize("caller", ["worker thread", "event loop"])
    async def test_close_kicks_on_loop_thread(self, running, monkeypatch, caller):
        """Exported, close() runs in a worker thread; another driver may call it from its async code."""
        driver = _console_driver(_idle_source)
        fanout = await running(driver._fanout)
        loop_thread = threading.get_ident()
        original_kick = fanout.kick

        def checked_kick():
            assert threading.get_ident() == loop_thread
            original_kick()

        monkeypatch.setattr(fanout, "kick", checked_kick)
        async with fanout.attach_exclusive() as stream:
            if caller == "worker thread":
                await run_sync_in_worker(driver.close)
            else:
                driver.close()
            with pytest.raises(EndOfStream):
                await stream.receive()

    @pytest.mark.anyio
    async def test_exported_close_while_serving_does_not_close_children_or_strip_logger_filter(self, running):
        closed = []

        class Child(Driver):
            @classmethod
            def client(cls) -> str:
                return "jumpstarter_driver_power.client.PowerClient"

            def close(self):
                closed.append(self)
                super().close()

        child = Child()
        driver = _console_driver(_idle_source, children={"child": child})
        async with driver._fanout.running():
            async with driver._fanout.attach_exclusive() as stream:
                await run_sync_in_worker(driver.close)
                with pytest.raises(EndOfStream):
                    await stream.receive()
            assert closed == []
            assert driver._logger_filter in driver.logger.filters  # ty: ignore[missing-attribute]

        # Teardown after serving() has ended still closes children and removes the filter.
        driver.close()
        assert closed == [child]
        assert driver._logger_filter not in driver.logger.filters  # ty: ignore[missing-attribute]

    def test_close_after_serving_still_closes_children(self):
        closed = []

        class Child(Driver):
            @classmethod
            def client(cls) -> str:
                return "jumpstarter_driver_power.client.PowerClient"

            def close(self):
                closed.append(self)
                super().close()

        child = Child()
        _console_driver(_idle_source, children={"child": child}).close()
        assert closed == [child]

    def test_a_driver_listing_the_mixin_after_driver_is_rejected(self):
        with pytest.raises(TypeError, match="must list FanOutStreamMixin before Driver"):

            class Misordered(Driver, FanOutStreamMixin):
                pass

    @pytest.mark.anyio
    @pytest.mark.parametrize("method", ["connect", "observe"])
    async def test_mixin_streams_via_method(self, running, method):
        a_tx, a_rx = create_memory_object_stream[bytes](32)
        b_tx, _b_rx = create_memory_object_stream[bytes](32)

        @asynccontextmanager
        async def factory():
            yield StapledObjectStream(b_tx, a_rx)

        driver = _console_driver(factory)
        await running(driver._fanout)

        async with getattr(driver, method)() as stream:
            await a_tx.send(b"via-" + method.encode())
            with anyio.fail_after(1):
                assert await stream.receive() == b"via-" + method.encode()

    @pytest.mark.anyio
    async def test_mixin_release_console_via_method(self, running):
        driver = _console_driver(_idle_source)
        fanout = await running(driver._fanout)

        async with fanout.attach_exclusive():
            assert fanout.status()["write_token_held"]
            await driver.release_console()
            assert not fanout.status()["write_token_held"]
            assert fanout.status()["observer_count"] == 1

    @pytest.mark.anyio
    async def test_mixin_console_status_via_method(self):
        status = await _console_driver(_idle_source).console_status()
        assert status == {
            "write_token_held": False,
            "observer_count": 0,
            "total_clients": 0,
            "reader_running": False,
            "scrollback_bytes": 0,
        }
