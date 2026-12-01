"""The exporter's side of session fencing, against a fake controller.

Every status report and the unregistration carry the session epoch the
controller returned at registration. Reports are numbered in the order the
exporter decided on them, whichever path sends them, and a retry keeps its
report's number, so the controller can tell a late or repeated report from a
newer one. A report the controller refuses as stale is dropped, not retried.
"""

import logging
from dataclasses import dataclass, field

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


@dataclass(kw_only=True)
class FencingController(jumpstarter_pb2_grpc.ControllerServiceServicer):
    """Registers the exporter with session epoch EPOCH, records every status
    report attempt and answers them with `answers`, in order, then OK."""

    answers: list[grpc.StatusCode | None]
    reports: list[jumpstarter_pb2.ReportStatusRequest] = field(default_factory=list)
    unregisters: list[jumpstarter_pb2.UnregisterRequest] = field(default_factory=list)
    status: tuple[
        MemoryObjectSendStream[jumpstarter_pb2.StatusResponse],
        MemoryObjectReceiveStream[jumpstarter_pb2.StatusResponse],
    ] = field(default_factory=lambda: create_memory_object_stream[jumpstarter_pb2.StatusResponse](8))
    received: tuple[
        MemoryObjectSendStream[jumpstarter_pb2.ReportStatusRequest],
        MemoryObjectReceiveStream[jumpstarter_pb2.ReportStatusRequest],
    ] = field(default_factory=lambda: create_memory_object_stream[jumpstarter_pb2.ReportStatusRequest](8))

    async def Register(self, request, context):
        return jumpstarter_pb2.RegisterResponse(uuid="exporter-uuid", session_epoch=EPOCH)

    async def ReportStatus(self, request, context):
        self.reports.append(request)
        await self.received[0].send(request)
        answer = self.answers.pop(0) if self.answers else None
        if answer is not None:
            await context.abort(answer, "answered by the test")
        return jumpstarter_pb2.ReportStatusResponse()

    async def GetServiceEndpoints(self, request, context):
        return jumpstarter_pb2.GetServiceEndpointsResponse()

    async def Unregister(self, request, context):
        self.unregisters.append(request)
        return jumpstarter_pb2.UnregisterResponse()

    async def Status(self, request, context):
        async for status in self.status[1]:
            yield status

    async def Listen(self, request, context):
        await sleep_forever()
        yield jumpstarter_pb2.ListenResponse()


async def test_reports_carry_the_session_and_keep_their_number_through_retries(caplog):
    caplog.set_level(logging.INFO, logger="jumpstarter.exporter.exporter")
    # Registration's Available, then Lease ready lost once, then the Available
    # after the lease refused as stale; the rest, up to Offline at shutdown, OK.
    controller = FencingController(
        answers=[None, grpc.StatusCode.UNAVAILABLE, None, grpc.StatusCode.FAILED_PRECONDITION],
    )
    server = grpc.aio.server()
    port = server.add_insecure_port("127.0.0.1:0")
    jumpstarter_pb2_grpc.add_ControllerServiceServicer_to_server(controller, server)
    await server.start()

    async def channel_factory(token: str) -> grpc.aio.Channel:
        return grpc.aio.insecure_channel(f"127.0.0.1:{port}")

    exporter = Exporter(channel_factory=channel_factory, device_factory=MockPower, labels={})
    reports = controller.received[1]
    try:
        with fail_after(30):
            # Leaving `exporter` unregisters it, which sends Offline directly again.
            async with exporter, create_task_group() as tg:
                tg.start_soon(exporter.serve)
                await reports.receive()  # sent directly at registration
                await controller.status[0].send(
                    jumpstarter_pb2.StatusResponse(leased=True, lease_name="lease-1", client_name="client")
                )
                await reports.receive()  # Lease ready, through the queue, lost
                await reports.receive()  # and retried
                await controller.status[0].send(jumpstarter_pb2.StatusResponse(leased=False))
                await reports.receive()  # refused
                await controller.status[0].send(
                    jumpstarter_pb2.StatusResponse(leased=True, lease_name="lease-2", client_name="client")
                )
                await reports.receive()  # sent once the refused one is done with
                exporter.stop(should_unregister=True)
    finally:
        await server.stop(grace=None)

    sent = [(ExporterStatus.from_proto(r.status), r.sequence) for r in controller.reports]
    assert [status for status, _ in sent] == [
        ExporterStatus.AVAILABLE,
        ExporterStatus.LEASE_READY,
        ExporterStatus.LEASE_READY,
        ExporterStatus.AVAILABLE,
        ExporterStatus.LEASE_READY,
        ExporterStatus.OFFLINE,
    ]
    numbers = [number for _, number in sent]
    assert numbers[1] == numbers[2], "a retry must keep its report's number"
    assert numbers[0] < numbers[1] < numbers[3] < numbers[4] < numbers[5]
    assert {r.session_epoch for r in controller.reports} == {EPOCH}
    assert [r.session_epoch for r in controller.unregisters] == [EPOCH]
    exporter_records = [r for r in caplog.records if r.name == "jumpstarter.exporter.exporter"]
    assert [r.levelno for r in exporter_records if "refused status report" in r.getMessage()] == [logging.WARNING]
    assert not [r.getMessage() for r in exporter_records if r.levelno >= logging.ERROR]
