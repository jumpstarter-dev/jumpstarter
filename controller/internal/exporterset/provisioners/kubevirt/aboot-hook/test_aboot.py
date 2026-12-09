import stat
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

import aboot

SAMPLE_ARM64_DOMAIN = """\
<domain type="kvm" xmlns:qemu="http://libvirt.org/schemas/domain/qemu/1.0">
  <name>test-ns_test-vm</name>
  <os firmware="efi">
    <type arch="aarch64" machine="virt-rhel9.4.0">hvm</type>
    <loader readonly="yes" type="pflash">/usr/share/AAVMF/AAVMF_CODE.fd</loader>
    <nvram template="/usr/share/AAVMF/AAVMF_VARS.fd">/var/lib/libvirt/qemu/nvram/test.fd</nvram>
    <firmware><feature enabled="no" name="secure-boot"/></firmware>
  </os>
  <features>
    <acpi/>
    <gic version="2"/>
  </features>
  <devices>
    <disk type="file" device="disk" model="virtio-non-transitional">
      <driver name="qemu" type="raw" iothread="1">
        <iothreads><iothread id="1"/></iothreads>
      </driver>
      <target dev="vda" bus="virtio"/>
      <alias name="ua-root"/>
      <address type="pci" domain="0x0000" bus="0x04" slot="0x00" function="0x0"/>
    </disk>
    <disk type="file" device="disk" model="virtio-non-transitional">
      <target dev="vdb" bus="virtio"/>
      <alias name="ua-data"/>
    </disk>
    <interface type="ethernet">
      <model type="virtio-non-transitional"/>
      <rom enabled="no"/>
      <alias name="ua-default"/>
    </interface>
    <interface type="ethernet">
      <model type="virtio-non-transitional"/>
      <alias name="ua-extra"/>
    </interface>
    <controller type="virtio-serial" model="virtio-non-transitional"/>
    <channel type="unix">
      <target type="virtio" name="org.qemu.guest_agent.0"/>
    </channel>
    <console type="pty">
      <target type="serial" port="0"/>
    </console>
    <input type="tablet" bus="virtio"/>
    <video>
      <model type="virtio" heads="1"/>
    </video>
    <memballoon model="virtio"/>
    <rng model="virtio-non-transitional"/>
  </devices>
</domain>
"""


def find_element(parent: ET.Element, path: str) -> ET.Element:
    child = parent.find(path)
    assert child is not None, f"missing domain XML element {path}"
    return child


class ConfigureDomainTest(unittest.TestCase):
    def test_configures_arm64_virt_domain_for_aboot(self):
        firmware = Path("/var/run/kubevirt-abootqemukvm/firmware/u-boot.bin")
        result = aboot.configure_domain(SAMPLE_ARM64_DOMAIN, firmware)
        domain = ET.fromstring(result)

        os_config = find_element(domain, "os")
        self.assertNotIn("firmware", os_config.attrib)
        self.assertIsNone(os_config.find("nvram"))
        self.assertIsNone(os_config.find("firmware"))
        loaders = os_config.findall("loader")
        self.assertEqual(len(loaders), 1)
        self.assertEqual(loaders[0].get("type"), "rom")
        self.assertEqual(loaders[0].get("readonly"), "yes")
        self.assertEqual(loaders[0].text, str(firmware))

        features = find_element(domain, "features")
        self.assertIsNone(features.find("acpi"))
        gics = features.findall("gic")
        self.assertEqual(len(gics), 1)
        self.assertEqual(gics[0].get("version"), "3")

        root_disk = find_element(domain, "./devices/disk/alias[@name='ua-root']/..")
        self.assertNotIn("model", root_disk.attrib)
        driver = find_element(root_disk, "driver")
        self.assertNotIn("iothread", driver.attrib)
        self.assertEqual(driver.findall("iothreads"), [])
        self.assertEqual(find_element(root_disk, "address").get("type"), "virtio-mmio")

        default_nic = find_element(domain, "./devices/interface/alias[@name='ua-default']/..")
        self.assertEqual(find_element(default_nic, "model").get("type"), "virtio")
        self.assertEqual(default_nic.findall("rom"), [])
        self.assertEqual(find_element(default_nic, "address").get("type"), "virtio-mmio")

        # Other virtio devices stay explicitly pinned to PCI so they do not claim MMIO slots.
        data_disk = find_element(domain, "./devices/disk/alias[@name='ua-data']/..")
        self.assertEqual(find_element(data_disk, "address").get("type"), "pci")
        extra_nic = find_element(domain, "./devices/interface/alias[@name='ua-extra']/..")
        self.assertEqual(find_element(extra_nic, "address").get("type"), "pci")
        self.assertEqual(find_element(domain, "./devices/controller[@type='virtio-serial']/address").get("type"), "pci")
        self.assertEqual(find_element(domain, "./devices/input[@bus='virtio']/address").get("type"), "pci")
        self.assertEqual(find_element(domain, "./devices/video/address").get("type"), "pci")
        self.assertEqual(find_element(domain, "./devices/memballoon/address").get("type"), "pci")
        self.assertEqual(find_element(domain, "./devices/rng/address").get("type"), "pci")

        # virtio-serial channels and serial consoles must not get PCI addresses.
        self.assertIsNone(domain.find("./devices/channel/address"))
        self.assertIsNone(domain.find("./devices/console/address"))

    def test_rejects_non_arm64_or_non_virt_machine(self):
        x86_xml = SAMPLE_ARM64_DOMAIN.replace('arch="aarch64"', 'arch="x86_64"')
        with self.assertRaisesRegex(ValueError, "Arm64 virt machine"):
            aboot.configure_domain(x86_xml, Path("/u-boot.bin"))

        non_virt_xml = SAMPLE_ARM64_DOMAIN.replace('machine="virt-rhel9.4.0"', 'machine="q35"')
        with self.assertRaisesRegex(ValueError, "Arm64 virt machine"):
            aboot.configure_domain(non_virt_xml, Path("/u-boot.bin"))

    def test_rejects_missing_root_disk_or_default_interface(self):
        no_root = SAMPLE_ARM64_DOMAIN.replace("ua-root", "ua-other")
        with self.assertRaisesRegex(ValueError, "virtio root disk"):
            aboot.configure_domain(no_root, Path("/u-boot.bin"))

        no_nic = SAMPLE_ARM64_DOMAIN.replace("ua-default", "ua-other")
        with self.assertRaisesRegex(ValueError, "default interface"):
            aboot.configure_domain(no_nic, Path("/u-boot.bin"))

    def test_stage_firmware_sets_readable_directory_and_file_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "u-boot.bin"
            src.write_bytes(b"uboot-image")
            dest_dir = root / "firmware"
            aboot.stage_firmware(src, dest_dir)
            dest = dest_dir / "u-boot.bin"
            self.assertEqual(dest.read_bytes(), b"uboot-image")
            self.assertEqual(stat.S_IMODE(dest_dir.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o644)


if __name__ == "__main__":
    unittest.main()
