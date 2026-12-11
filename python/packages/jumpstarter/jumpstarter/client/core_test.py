"""Tests for AsyncDriverClient async status methods."""

from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import anyio
import pytest
from anyio.from_thread import BlockingPortal
from grpc import StatusCode
from grpc.aio import AioRpcError

from jumpstarter.client.client import client_from_path
from jumpstarter.client.core import AsyncDriverClient, ConsoleInUse, DriverError
from jumpstarter.common import ExporterStatus, Metadata
from jumpstarter.common.exceptions import CONSOLE_IN_USE_MARKER
from jumpstarter.driver import Driver, exportstream
from jumpstarter.exporter.auth import PassphraseInterceptor
from jumpstarter.exporter.session import Session

pytestmark = pytest.mark.anyio


class MockAioRpcError(AioRpcError):
    """Mock gRPC error for testing that properly inherits from AioRpcError."""

    def __init__(self, status_code: StatusCode, message: str = ""):
        self._status_code = status_code
        self._message = message

    def code(self) -> StatusCode:
        return self._status_code

    def details(self) -> str:
        return self._message


def create_mock_rpc_error(code: StatusCode, details: str = "") -> MockAioRpcError:
    """Create a mock AioRpcError with the specified status code."""
    return MockAioRpcError(code, details)


async def test_stream_async_hides_console_marker_from_python_callers() -> None:
    stub = MagicMock()
    context = MagicMock()
    context.initial_metadata = AsyncMock(
        side_effect=create_mock_rpc_error(
            StatusCode.FAILED_PRECONDITION,
            f"{CONSOLE_IN_USE_MARKER} Console in use by another client.",
        )
    )
    stub.Stream.return_value = context
    client = AsyncDriverClient(stub=stub)

    with pytest.raises(ConsoleInUse, match="Console in use") as exc_info:
        async with client.stream_async("connect"):
            pass

    # Still a DriverError, so existing handlers are unaffected.
    assert isinstance(exc_info.value, DriverError)

    assert CONSOLE_IN_USE_MARKER not in str(exc_info.value)


async def test_stream_async_translates_console_in_use_abort_before_headers() -> None:
    # Real grpc-aio behavior when the exporter aborts before sending headers:
    # initial_metadata() resolves empty and the status sits on the finished call.
    stub = MagicMock()
    context = MagicMock()
    context.initial_metadata = AsyncMock(return_value=())
    context.done.return_value = True
    context.code = AsyncMock(return_value=StatusCode.FAILED_PRECONDITION)
    context.details = AsyncMock(return_value=f"{CONSOLE_IN_USE_MARKER} Console in use by another client.")
    stub.Stream.return_value = context
    client = AsyncDriverClient(stub=stub)

    with pytest.raises(ConsoleInUse, match="Console in use") as exc_info:
        async with client.stream_async("connect"):
            pass

    # Still a DriverError, so existing handlers are unaffected.
    assert isinstance(exc_info.value, DriverError)

    assert CONSOLE_IN_USE_MARKER not in str(exc_info.value)


@dataclass(kw_only=True)
class SlowToAttachDriver(Driver):
    """Driver whose stream waits before replying and records when the stream ends."""

    waiting: anyio.Event = field(default_factory=anyio.Event)
    left: anyio.Event = field(default_factory=anyio.Event)

    @classmethod
    def client(cls):
        return "jumpstarter.client.DriverClient"

    @exportstream
    @asynccontextmanager
    async def connect(self):
        self.waiting.set()
        try:
            await anyio.sleep_forever()
            yield  # pragma: no cover
        finally:
            self.left.set()


@pytest.mark.parametrize("passphrase", [None, "secret"], ids=["plain", "intercepted"])
async def test_stream_async_left_before_the_exporter_replies_ends_the_exporters_side(passphrase) -> None:
    driver = SlowToAttachDriver()
    interceptors = [PassphraseInterceptor(passphrase)] if passphrase else None
    with Session(root_device=driver) as session:
        async with (
            BlockingPortal() as portal,
            session.serve_tcp_async("127.0.0.1", 0, interceptors=interceptors) as port,
        ):
            with ExitStack() as stack:
                async with client_from_path(
                    f"127.0.0.1:{port}", portal, stack, allow=[], unsafe=True, insecure=True, passphrase=passphrase
                ) as client:
                    with anyio.fail_after(5):
                        async with anyio.create_task_group() as tg:

                            async def leave_while_waiting():
                                async with client.stream_async("connect"):
                                    pass  # pragma: no cover

                            tg.start_soon(leave_while_waiting)
                            await driver.waiting.wait()
                            tg.cancel_scope.cancel()

                    with anyio.fail_after(5):
                        await driver.left.wait()


def create_status_response(
    status: ExporterStatus,
    version: int = 1,
    message: str = "",
):
    """Create a mock GetStatusResponse."""
    response = MagicMock()
    response.status = status.to_proto()
    response.status_version = version
    response.message = message
    return response


def create_end_session_response(success: bool = True, message: str = ""):
    """Create a mock EndSessionResponse."""
    response = MagicMock()
    response.success = success
    response.message = message
    return response


@dataclass(kw_only=True)
class MockAsyncDriverClient(Metadata):
    """Minimal mock for testing AsyncDriverClient methods."""
    stub: MagicMock

    def __post_init__(self):
        import logging
        self.logger = logging.getLogger("MockAsyncDriverClient")
        self._status_monitor = None

    async def get_status_async(self) -> ExporterStatus | None:
        """Get the current exporter status."""
        try:
            response = await self.stub.GetStatus(MagicMock())
            return ExporterStatus.from_proto(response.status)
        except AioRpcError as e:
            if e.code() == StatusCode.UNIMPLEMENTED:
                return None
            raise

    async def end_session_async(self) -> bool:
        """End the current session and trigger the afterLease hook."""
        try:
            response = await self.stub.EndSession(MagicMock())
            return response.success
        except AioRpcError as e:
            if e.code() == StatusCode.UNIMPLEMENTED:
                return False
            if e.code() in (StatusCode.UNAVAILABLE, StatusCode.CANCELLED):
                return True
            if e.code() == StatusCode.UNKNOWN and "Stream removed" in str(e.details()):
                return True
            raise

    async def wait_for_hook_status(self, target_status: ExporterStatus, timeout: float = 60.0) -> bool:
        """Wait for exporter to reach a target status using polling."""
        import anyio

        poll_interval = 0.1  # Fast for testing
        elapsed = 0.0

        while elapsed < timeout:
            try:
                status = await self.get_status_async()

                if status is None:
                    return True

                if status == target_status:
                    return True

                if status == ExporterStatus.AFTER_LEASE_HOOK_FAILED:
                    return True

            except AioRpcError:
                return False

            await anyio.sleep(poll_interval)
            elapsed += poll_interval

        return False


class TestAsyncDriverClientGetStatus:
    async def test_get_status_returns_exporter_status(self) -> None:
        """Test that get_status_async() returns the correct ExporterStatus."""
        stub = MagicMock()
        stub.GetStatus = AsyncMock(return_value=create_status_response(ExporterStatus.LEASE_READY))

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        status = await client.get_status_async()

        assert status == ExporterStatus.LEASE_READY
        stub.GetStatus.assert_called_once()

    async def test_get_status_unimplemented_returns_none(self) -> None:
        """Test that get_status_async() returns None when UNIMPLEMENTED."""
        stub = MagicMock()
        stub.GetStatus = AsyncMock(side_effect=create_mock_rpc_error(StatusCode.UNIMPLEMENTED))

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        status = await client.get_status_async()

        assert status is None

    async def test_get_status_all_statuses(self) -> None:
        """Test that get_status_async() correctly converts all status values."""
        statuses = [
            ExporterStatus.UNSPECIFIED,
            ExporterStatus.OFFLINE,
            ExporterStatus.AVAILABLE,
            ExporterStatus.BEFORE_LEASE_HOOK,
            ExporterStatus.LEASE_READY,
            ExporterStatus.AFTER_LEASE_HOOK,
            ExporterStatus.BEFORE_LEASE_HOOK_FAILED,
            ExporterStatus.AFTER_LEASE_HOOK_FAILED,
        ]

        for expected_status in statuses:
            stub = MagicMock()
            stub.GetStatus = AsyncMock(return_value=create_status_response(expected_status))
            client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

            status = await client.get_status_async()

            assert status == expected_status


class TestAsyncDriverClientEndSession:
    async def test_end_session_success(self) -> None:
        """Test that end_session_async() returns True on success."""
        stub = MagicMock()
        stub.EndSession = AsyncMock(return_value=create_end_session_response(success=True))

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        result = await client.end_session_async()

        assert result is True
        stub.EndSession.assert_called_once()

    async def test_end_session_unimplemented(self) -> None:
        """Test that end_session_async() returns False when UNIMPLEMENTED."""
        stub = MagicMock()
        stub.EndSession = AsyncMock(side_effect=create_mock_rpc_error(StatusCode.UNIMPLEMENTED))

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        result = await client.end_session_async()

        assert result is False

    async def test_end_session_unavailable_treated_as_success(self) -> None:
        """Test that end_session_async() returns True when UNAVAILABLE (lease released)."""
        stub = MagicMock()
        stub.EndSession = AsyncMock(side_effect=create_mock_rpc_error(StatusCode.UNAVAILABLE))

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        result = await client.end_session_async()

        assert result is True

    async def test_end_session_cancelled_treated_as_success(self) -> None:
        """Test that end_session_async() returns True when CANCELLED (connection dropped)."""
        stub = MagicMock()
        stub.EndSession = AsyncMock(side_effect=create_mock_rpc_error(StatusCode.CANCELLED))

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        result = await client.end_session_async()

        assert result is True

    async def test_end_session_stream_removed_treated_as_success(self) -> None:
        """Test that end_session_async() returns True when stream removed (lease released)."""
        error = create_mock_rpc_error(StatusCode.UNKNOWN, "Stream removed")
        stub = MagicMock()
        stub.EndSession = AsyncMock(side_effect=error)

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        result = await client.end_session_async()

        assert result is True


class TestAsyncDriverClientWaitForHookStatus:
    async def test_wait_for_hook_status_reaches_target(self) -> None:
        """Test that wait_for_hook_status() returns True when target is reached."""
        stub = MagicMock()
        # First call returns AFTER_LEASE_HOOK, second call returns AVAILABLE
        stub.GetStatus = AsyncMock(
            side_effect=[
                create_status_response(ExporterStatus.AFTER_LEASE_HOOK),
                create_status_response(ExporterStatus.AVAILABLE),
            ]
        )

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        result = await client.wait_for_hook_status(ExporterStatus.AVAILABLE, timeout=1.0)

        assert result is True

    async def test_wait_for_hook_status_hook_failed(self) -> None:
        """Test that wait_for_hook_status() returns True when hook fails."""
        stub = MagicMock()
        stub.GetStatus = AsyncMock(
            return_value=create_status_response(ExporterStatus.AFTER_LEASE_HOOK_FAILED)
        )

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        result = await client.wait_for_hook_status(ExporterStatus.AVAILABLE, timeout=1.0)

        assert result is True

    async def test_wait_for_hook_status_timeout(self) -> None:
        """Test that wait_for_hook_status() returns False on timeout."""
        stub = MagicMock()
        # Always return AFTER_LEASE_HOOK (never reaches target)
        stub.GetStatus = AsyncMock(
            return_value=create_status_response(ExporterStatus.AFTER_LEASE_HOOK)
        )

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        result = await client.wait_for_hook_status(ExporterStatus.AVAILABLE, timeout=0.2)

        assert result is False

    async def test_wait_for_hook_status_connection_error(self) -> None:
        """Test that wait_for_hook_status() returns False on connection error."""
        stub = MagicMock()
        stub.GetStatus = AsyncMock(
            side_effect=create_mock_rpc_error(StatusCode.UNAVAILABLE)
        )

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        result = await client.wait_for_hook_status(ExporterStatus.AVAILABLE, timeout=1.0)

        assert result is False

    async def test_wait_for_hook_status_unimplemented_returns_true(self) -> None:
        """Test that wait_for_hook_status() returns True when GetStatus not implemented."""
        stub = MagicMock()
        stub.GetStatus = AsyncMock(
            side_effect=create_mock_rpc_error(StatusCode.UNIMPLEMENTED)
        )

        client = MockAsyncDriverClient(uuid=uuid4(), labels={}, stub=stub)

        result = await client.wait_for_hook_status(ExporterStatus.AVAILABLE, timeout=1.0)

        # Should return True (backward compatibility - assume hook complete)
        assert result is True


class TestAsyncDriverClientWaitForLeaseReadyMonitored:
    @pytest.mark.parametrize(
        "error", [create_mock_rpc_error(StatusCode.UNIMPLEMENTED), NotImplementedError()], ids=["grpc", "stub"]
    )
    async def test_old_exporter_is_ready_before_and_after_discovery(self, error: Exception) -> None:
        """An exporter without GetStatus counts as LEASE_READY for a wait that is
        pending when the RPC fails, and for later waits once the client knows."""
        reply = anyio.Event()

        async def get_status(request, timeout=None):
            await reply.wait()
            raise error

        stub = MagicMock()
        stub.GetStatus = AsyncMock(side_effect=get_status)
        client = AsyncDriverClient(stub=stub)

        with anyio.fail_after(5):
            async with client.status_monitor_async() as monitor, anyio.create_task_group() as tg:
                tg.start_soon(client.wait_for_lease_ready_monitored, 2.0)
                await anyio.wait_all_tasks_blocked()
                assert monitor._active_waiters == 1
                reply.set()

            async with client.status_monitor_async():
                await client.wait_for_lease_ready_monitored(timeout=2.0)

        stub.GetStatus.assert_awaited_once()


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [("phone", "[phone] adb started"), (None, "adb started")],
    ids=["role-prefix", "no-prefix"],
)
async def test_log_stream_prefix_says_where_a_line_comes_from(caplog, prefix, expected) -> None:
    import logging
    from types import SimpleNamespace

    from jumpstarter_protocol import jumpstarter_pb2

    delivered = anyio.Event()

    async def responses():
        yield jumpstarter_pb2.LogStreamResponse(message="adb started", severity="INFO")
        delivered.set()
        await anyio.sleep_forever()

    client = SimpleNamespace(stub=MagicMock(LogStream=lambda _: responses()), logger=logging.getLogger("test"))
    kwargs = {} if prefix is None else {"prefix": prefix}
    with caplog.at_level(logging.INFO, logger="exporter:system"):
        async with AsyncDriverClient.log_stream_async(client, show_all_logs=True, **kwargs):  # ty: ignore[invalid-argument-type]
            with anyio.fail_after(5):
                await delivered.wait()
    records = [r for r in caplog.records if r.name == "exporter:system"]
    assert [r.getMessage() for r in records] == [expected]


class _PostInitRecorder:
    def __post_init__(self):
        self.next_post_init_ran = True


class _ClientWithPostInitMixin(AsyncDriverClient, _PostInitRecorder):
    pass


def test_post_init_runs_the_post_init_of_a_mixin_after_the_client():
    client = _ClientWithPostInitMixin(stub=MagicMock())

    assert client.next_post_init_ran
