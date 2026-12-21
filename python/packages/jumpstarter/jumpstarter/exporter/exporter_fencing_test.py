"""The exporter's side of session fencing, against a fake controller.

Every status report and the unregistration carry the session epoch the
controller returned at registration. Reports are numbered in the order the
exporter decided on them, and a report keeps its number when sent again, so the
controller can tell a late or repeated report from a newer one. That makes
sending a report again safe, and the exporter does so until the controller
answers it: applied, or refused as stale. Only then, or when a newer status
replaces it, does the exporter stop sending it.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import anyio
import grpc
import pytest
from anyio import create_memory_object_stream, create_task_group, fail_after, sleep_forever
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from jumpstarter_driver_power.driver import MockPower
from jumpstarter_protocol import jumpstarter_pb2, jumpstarter_pb2_grpc

from jumpstarter.common import ExporterStatus
from jumpstarter.exporter.exporter import Exporter

pytestmark = pytest.mark.anyio

EPOCH = 7
LEASED = jumpstarter_pb2.StatusResponse(leased=True, lease_name="lease-1", client_name="client")

Answer = Callable[[jumpstarter_pb2.ReportStatusRequest], grpc.StatusCode | None]


def in_turn(*codes: grpc.StatusCode | None) -> Answer:
    """Answers status reports with codes, one per attempt, then OK."""
    remaining = list(codes)
    return lambda request: remaining.pop(0) if remaining else None


@dataclass(kw_only=True)
class FencingController(jumpstarter_pb2_grpc.ControllerServiceServicer):
    """Registers the exporter with session epoch `epoch`, and records every
    status report and unregistration attempt, and the reports it had applied
    when the Status stream connected. `answer` decides how each status report
    is answered (None is OK), `unregister_answers` the unregistrations, one per
    attempt, then OK."""

    epoch: int = EPOCH
    answer: Answer = field(default_factory=in_turn)
    unregister_answers: list[grpc.StatusCode] = field(default_factory=list)
    reports: list[jumpstarter_pb2.ReportStatusRequest] = field(default_factory=list)
    unregisters: list[jumpstarter_pb2.UnregisterRequest] = field(default_factory=list)
    applied: list[jumpstarter_pb2.ReportStatusRequest] = field(default_factory=list)
    applied_at_status_connect: list[jumpstarter_pb2.ReportStatusRequest] | None = None
    status_connected: anyio.Event = field(default_factory=anyio.Event)
    status: tuple[
        MemoryObjectSendStream[jumpstarter_pb2.StatusResponse],
        MemoryObjectReceiveStream[jumpstarter_pb2.StatusResponse],
    ] = field(default_factory=lambda: create_memory_object_stream[jumpstarter_pb2.StatusResponse](8))
    received: tuple[
        MemoryObjectSendStream[jumpstarter_pb2.ReportStatusRequest],
        MemoryObjectReceiveStream[jumpstarter_pb2.ReportStatusRequest],
    ] = field(default_factory=lambda: create_memory_object_stream[jumpstarter_pb2.ReportStatusRequest](8))

    async def next_report(self) -> jumpstarter_pb2.ReportStatusRequest:
        return await self.received[1].receive()

    async def Register(self, request, context):
        return jumpstarter_pb2.RegisterResponse(uuid="exporter-uuid", session_epoch=self.epoch)

    async def ReportStatus(self, request, context):
        self.reports.append(request)
        await self.received[0].send(request)
        answer = self.answer(request)
        if answer is not None:
            await context.abort(answer, "answered by the test")
        self.applied.append(request)
        return jumpstarter_pb2.ReportStatusResponse()

    async def GetServiceEndpoints(self, request, context):
        return jumpstarter_pb2.GetServiceEndpointsResponse()

    async def Unregister(self, request, context):
        self.unregisters.append(request)
        if self.unregister_answers:
            await context.abort(self.unregister_answers.pop(0), "answered by the test")
        return jumpstarter_pb2.UnregisterResponse()

    async def Status(self, request, context):
        self.applied_at_status_connect = list(self.applied)
        self.status_connected.set()
        # A controller sends the exporter's current status as the stream connects.
        yield jumpstarter_pb2.StatusResponse(leased=False)
        async for status in self.status[1]:
            yield status

    async def Listen(self, request, context):
        await sleep_forever()
        yield jumpstarter_pb2.ListenResponse()


async def run_exporter(controller: FencingController, scenario: Callable[[Exporter], Awaitable[None]]) -> None:
    """Run an exporter against controller through scenario, then stop it and
    let it unregister."""
    server = grpc.aio.server()
    port = server.add_insecure_port("127.0.0.1:0")
    jumpstarter_pb2_grpc.add_ControllerServiceServicer_to_server(controller, server)
    await server.start()

    async def channel_factory(token: str) -> grpc.aio.Channel:
        return grpc.aio.insecure_channel(f"127.0.0.1:{port}")

    exporter = Exporter(channel_factory=channel_factory, device_factory=MockPower, labels={})
    try:
        with fail_after(30):
            # Leaving `exporter` unregisters it.
            async with exporter, create_task_group() as tg:
                tg.start_soon(exporter.serve)
                await scenario(exporter)
                exporter.stop(should_unregister=True)
    finally:
        await server.stop(grace=None)


def sent(controller: FencingController) -> list[tuple[ExporterStatus, int]]:
    return [(ExporterStatus.from_proto(r.status), r.sequence) for r in controller.reports]


async def test_reports_carry_the_session_and_keep_their_number_through_retries():
    # Registration's Available, then Lease ready lost once; the rest OK.
    controller = FencingController(answer=in_turn(None, grpc.StatusCode.UNAVAILABLE))

    async def scenario(exporter: Exporter) -> None:
        await controller.next_report()  # Available, made at registration
        await controller.status[0].send(LEASED)
        await controller.next_report()  # Lease ready, lost
        await controller.next_report()  # and sent again
        await controller.status[0].send(jumpstarter_pb2.StatusResponse(leased=False))
        await controller.next_report()  # Available after the lease
        await controller.status[0].send(
            jumpstarter_pb2.StatusResponse(leased=True, lease_name="lease-2", client_name="client")
        )
        await controller.next_report()  # Lease ready for the second lease

    await run_exporter(controller, scenario)

    assert [status for status, _ in sent(controller)] == [
        ExporterStatus.AVAILABLE,
        ExporterStatus.LEASE_READY,
        ExporterStatus.LEASE_READY,
        ExporterStatus.AVAILABLE,
        ExporterStatus.LEASE_READY,
    ]
    numbers = [number for _, number in sent(controller)]
    assert numbers[1] == numbers[2], "a report sent again must keep its number"
    assert numbers[0] < numbers[1] < numbers[3] < numbers[4]
    assert {r.session_epoch for r in controller.reports} == {EPOCH}


@pytest.mark.parametrize(
    "error",
    [
        # What a controller answers when every attempt of the status write
        # conflicted: older controllers say INTERNAL, newer ones UNAVAILABLE.
        grpc.StatusCode.INTERNAL,
        grpc.StatusCode.UNAVAILABLE,
    ],
)
async def test_report_is_sent_again_until_the_controller_applies_it(error):
    controller = FencingController(answer=in_turn(error))

    async def scenario(exporter: Exporter) -> None:
        await controller.next_report()  # failed
        await controller.next_report()  # applied

    await run_exporter(controller, scenario)

    available = [(ExporterStatus.AVAILABLE, 1)]
    assert sent(controller) == available * 2


@pytest.mark.parametrize("refusal", [grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.PERMISSION_DENIED])
async def test_refused_credentials_end_serve_instead_of_sending_the_report_again(refusal):
    # No report gets through while the controller refuses the exporter's
    # credentials, and the Status stream, which ends serve() on such a refusal,
    # only opens once the report made at registration is delivered. Exit code 75
    # lets a service manager start a process that reloads them.
    controller = FencingController(answer=lambda request: refusal)
    exporters: list[Exporter] = []

    async def scenario(exporter: Exporter) -> None:
        exporters.append(exporter)
        await sleep_forever()

    with pytest.raises(BaseExceptionGroup) as raised:
        await run_exporter(controller, scenario)

    assert raised.group_contains(grpc.aio.AioRpcError, match=refusal.name, depth=None)
    assert exporters[0].exit_code == 75
    assert sent(controller) == [(ExporterStatus.AVAILABLE, 1)]


async def test_exporter_whose_session_was_replaced_exits_to_register_again():
    # A second process with the same credentials registered, and may be gone
    # again. Nothing this process reports is applied any more, so every lease it
    # took would fail. Exit code 75 has it started again with a new session.
    lease_ready = ExporterStatus.LEASE_READY.to_proto()
    controller = FencingController(
        answer=lambda request: grpc.StatusCode.FAILED_PRECONDITION if request.status == lease_ready else None,
    )

    async def scenario(exporter: Exporter) -> None:
        await controller.next_report()  # Available, made at registration
        await controller.status[0].send(LEASED)
        while exporter.exit_code is None:
            await anyio.sleep(0.01)
        assert exporter.exit_code == 75

    await run_exporter(controller, scenario)

    assert sent(controller) == [(ExporterStatus.AVAILABLE, 1), (ExporterStatus.LEASE_READY, 2)]


async def test_newer_status_replaces_a_report_being_retried():
    # The controller never applies Lease ready; the Available that follows it
    # once the lease ends must still get through, and Lease ready must not be
    # sent after it.
    lease_ready = ExporterStatus.LEASE_READY.to_proto()
    controller = FencingController(
        answer=lambda request: grpc.StatusCode.INTERNAL if request.status == lease_ready else None,
    )

    async def scenario(exporter: Exporter) -> None:
        await controller.next_report()  # Available, made at registration
        await controller.status[0].send(LEASED)
        await controller.next_report()  # Lease ready, failed
        await controller.status[0].send(jumpstarter_pb2.StatusResponse(leased=False))
        while (await controller.next_report()).status == lease_ready:
            pass

    await run_exporter(controller, scenario)

    first, *retried, last = sent(controller)
    assert first == (ExporterStatus.AVAILABLE, 1)
    assert set(retried) == {(ExporterStatus.LEASE_READY, 2)}
    assert last == (ExporterStatus.AVAILABLE, 3)


async def test_registration_report_is_applied_before_the_status_stream_connects():
    # When the Status stream connects, controllers clear an Offline status (the
    # previous process's Unregister leaves one) from what they read beforehand,
    # overwriting a report applied in between. The report made at registration
    # must be applied first, also when it takes more than one attempt.
    controller = FencingController(answer=in_turn(grpc.StatusCode.UNAVAILABLE))

    async def scenario(exporter: Exporter) -> None:
        await controller.status_connected.wait()

    await run_exporter(controller, scenario)

    applied = controller.applied_at_status_connect
    assert applied is not None
    assert [(ExporterStatus.from_proto(r.status), r.sequence) for r in applied] == [(ExporterStatus.AVAILABLE, 1)]


@pytest.mark.parametrize("stop_after_reports", [0, 2], ids=["before-first-send", "while-sending-again"])
async def test_stop_does_not_wait_for_the_registration_report(stop_after_reports):
    # The report made at registration is sent until the controller answers it,
    # which may be never. A stop requested before it is first sent, or while it
    # is being sent again, ends serve() and still unregisters.
    controller = FencingController(answer=lambda request: grpc.StatusCode.UNAVAILABLE)

    async def scenario(exporter: Exporter) -> None:
        for _ in range(stop_after_reports):
            await controller.next_report()

    await run_exporter(controller, scenario)

    assert controller.applied_at_status_connect is None
    assert [r.session_epoch for r in controller.unregisters] == [EPOCH]


@pytest.mark.parametrize(
    ("answer", "logged"),
    [
        # Stale: a later registration replaced the session, or a newer report was applied.
        (grpc.StatusCode.FAILED_PRECONDITION, "Controller refused status report 1 (AVAILABLE) of session epoch 7"),
        # A controller that predates ReportStatus.
        (grpc.StatusCode.UNIMPLEMENTED, "ReportStatus not supported by controller"),
    ],
)
async def test_final_answer_is_not_sent_again(answer, logged, caplog):
    caplog.set_level(logging.WARNING, logger="jumpstarter.exporter.exporter")
    controller = FencingController(answer=in_turn(answer))

    async def scenario(exporter: Exporter) -> None:
        await controller.next_report()
        # Past the backoff after a first failure, after which a report not
        # answered for good would have been sent again.
        await anyio.sleep(1.5)

    await run_exporter(controller, scenario)

    assert sent(controller) == [(ExporterStatus.AVAILABLE, 1)]
    assert any(r.getMessage().startswith(logged) for r in caplog.records)


@pytest.mark.parametrize(
    ("epoch", "reported_at_shutdown"),
    [
        # Unregister alone marks the exporter offline and ends the session.
        (EPOCH, []),
        # A controller that returns no epoch may predate marking the exporter
        # offline on Unregister (v0.9.0 does), so it is told first.
        (0, [ExporterStatus.OFFLINE]),
    ],
)
async def test_unregister_is_sent_again_until_the_controller_answers(epoch, reported_at_shutdown):
    controller = FencingController(epoch=epoch, unregister_answers=[grpc.StatusCode.UNAVAILABLE])

    async def scenario(exporter: Exporter) -> None:
        await controller.next_report()  # Available, made at registration

    await run_exporter(controller, scenario)

    assert [status for status, _ in sent(controller)][1:] == reported_at_shutdown
    assert [r.session_epoch for r in controller.unregisters] == [epoch, epoch]
