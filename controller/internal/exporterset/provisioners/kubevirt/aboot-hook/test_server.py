import tempfile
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


if __name__ == "__main__":
    unittest.main()
