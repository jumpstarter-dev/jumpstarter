import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from xml.etree import ElementTree

import grpc
import plugin_pb2
import plugin_pb2_grpc
from server import serve
from test_aboot import SAMPLE_ARM64_DOMAIN, find_element


class PluginTest(unittest.TestCase):
    def test_both_kubevirt_rpcs_stage_firmware_and_return_usable_domain(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            socket = root / "hook.sock"
            source = root / "u-boot.bin"
            source.write_bytes(b"uboot-image")
            shared_dir = root / "firmware"
            server = serve(socket, source, shared_dir)
            self.addCleanup(server.stop, 0)

            request = plugin_pb2.DomainRequest(domain=SAMPLE_ARM64_DOMAIN.encode())
            with grpc.insecure_channel(f"unix:{socket}") as channel:
                for rpc in (
                    plugin_pb2_grpc.DomainHookServiceStub(channel).MutateDomain,
                    plugin_pb2_grpc.LauncherHookServiceStub(channel).GuestDefinition,
                ):
                    with self.subTest(rpc=rpc):
                        response = rpc(request, timeout=5)
                        domain = ElementTree.fromstring(response.domain)
                        loader = shared_dir / source.name
                        self.assertEqual(find_element(domain, "os/loader").text, str(loader))
                        self.assertEqual(loader.read_bytes(), b"uboot-image")
                        # The next invocation may have a fresh shared volume, as on migration.
                        loader.unlink()

    def test_serve_replaces_stale_socket_file(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            socket = root / "nested" / "hook.sock"
            socket.parent.mkdir()
            socket.write_bytes(b"stale")
            source = root / "u-boot.bin"
            source.write_bytes(b"uboot-image")
            server = serve(socket, source, root / "firmware")
            self.addCleanup(server.stop, 0)
            with grpc.insecure_channel(f"unix:{socket}") as channel:
                response = plugin_pb2_grpc.LauncherHookServiceStub(channel).GuestDefinition(
                    plugin_pb2.DomainRequest(domain=SAMPLE_ARM64_DOMAIN.encode()),
                    timeout=5,
                )
                self.assertIn(b"u-boot.bin", response.domain)

    def test_run_exits_promptly_on_sigterm(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            socket = root / "hook.sock"
            source = root / "u-boot.bin"
            source.write_bytes(b"uboot-image")
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    (
                        "from pathlib import Path; from server import run; "
                        f"run(Path({str(socket)!r}), Path({str(source)!r}), Path({str(root / 'firmware')!r}))"
                    ),
                ],
                cwd=Path(__file__).parent,
            )
            try:
                deadline = time.monotonic() + 5
                while not socket.exists():
                    self.assertIsNone(proc.poll(), "server exited before creating socket")
                    self.assertLess(time.monotonic(), deadline, "timed out waiting for socket")
                    time.sleep(0.05)
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=5), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
