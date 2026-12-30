import signal
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree import ElementTree

import grpc
import plugin_pb2
import plugin_pb2_grpc
from aboot import configure_domain, stage_firmware


class UBootHook(
    plugin_pb2_grpc.DomainHookServiceServicer,
    plugin_pb2_grpc.LauncherHookServiceServicer,
):
    def __init__(self, firmware_source: Path, firmware_dir: Path):
        self.firmware_source = firmware_source
        self.firmware_dir = firmware_dir

    def MutateDomain(
        self, request: plugin_pb2.DomainRequest, context: grpc.ServicerContext
    ) -> plugin_pb2.DomainResponse:
        try:
            domain = configure_domain(request.domain, self.firmware_dir / self.firmware_source.name)
        except (ElementTree.ParseError, ValueError) as exc:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))

        try:
            stage_firmware(self.firmware_source, self.firmware_dir)
        except OSError as exc:
            context.abort(grpc.StatusCode.INTERNAL, f"cannot stage U-Boot firmware: {exc}")

        return plugin_pb2.DomainResponse(domain=domain.encode())

    def GuestDefinition(
        self, request: plugin_pb2.DomainRequest, context: grpc.ServicerContext
    ) -> plugin_pb2.DomainResponse:
        return self.MutateDomain(request, context)


def serve(socket_path: Path, firmware_source: Path, firmware_dir: Path) -> grpc.Server:
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    socket_path.unlink(missing_ok=True)
    server = grpc.server(ThreadPoolExecutor(max_workers=2))
    hook = UBootHook(firmware_source, firmware_dir)
    plugin_pb2_grpc.add_DomainHookServiceServicer_to_server(hook, server)
    plugin_pb2_grpc.add_LauncherHookServiceServicer_to_server(hook, server)
    server.add_insecure_port(f"unix:{socket_path}")
    server.start()
    return server


def run(socket_path: Path, firmware_source: Path, firmware_dir: Path) -> None:
    stop = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        stop.set()

    # PID 1 ignores SIGTERM with SIG_DFL; handle it so pod deletion does not wait for SIGKILL.
    prev_term = signal.signal(signal.SIGTERM, _handle_signal)
    prev_int = signal.signal(signal.SIGINT, _handle_signal)
    server = serve(socket_path, firmware_source, firmware_dir)
    try:
        stop.wait()
    finally:
        server.stop(grace=5).wait()
        signal.signal(signal.SIGTERM, prev_term)
        signal.signal(signal.SIGINT, prev_int)


if __name__ == "__main__":
    run(
        Path("/var/run/kubevirt-plugin/jumpstarter-abootqemukvm/hook.sock"),
        Path("/usr/share/u-boot.bin"),
        Path("/var/run/kubevirt-abootqemukvm/firmware"),
    )
