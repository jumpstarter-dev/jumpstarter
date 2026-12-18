import re
import shutil
import tempfile
from pathlib import Path
from xml.etree import ElementTree as ET

VIRTIO_MODELS = frozenset({"virtio", "virtio-transitional", "virtio-non-transitional"})

ET.register_namespace("qemu", "http://libvirt.org/schemas/domain/qemu/1.0")
ET.register_namespace("kubevirt", "http://kubevirt.io")


def use_transport(device, transport):
    old_address = device.find("address")
    if old_address is not None:
        device.remove(old_address)
    ET.SubElement(device, "address", type=transport)


def needs_pci_address(device):
    if device.find("address") is not None:
        return False
    if device.get("model") in VIRTIO_MODELS:
        return True
    if device.tag == "controller" and device.get("type") == "virtio-serial":
        return True
    if device.tag == "input" and device.get("bus") == "virtio":
        return True
    if device.find("target[@bus='virtio']") is not None:
        return True
    model = device.find("model")
    return model is not None and model.get("type") in VIRTIO_MODELS


def configure_domain(xml: str | bytes, firmware_path: Path) -> str:
    domain = ET.fromstring(xml)
    os_config = domain.find("os")
    if os_config is None:
        raise ValueError("abootqemukvm requires an Arm64 virt machine")
    machine = os_config.find("type")
    if (
        machine is None
        or machine.get("arch") != "aarch64"
        or not re.fullmatch(r"virt(?:-.+)?", machine.get("machine", ""))
    ):
        raise ValueError("abootqemukvm requires an Arm64 virt machine")

    devices = domain.find("devices")
    if devices is None:
        raise ValueError("abootqemukvm requires the provisioned virtio root disk and default interface")
    disk = devices.find("./disk/alias[@name='ua-root']/..")
    nic = devices.find("./interface/alias[@name='ua-default']/..")
    nic_model = nic.find("model") if nic is not None else None
    if disk is None or disk.find("target[@bus='virtio']") is None or nic is None or nic_model is None:
        raise ValueError("abootqemukvm requires the provisioned virtio root disk and default interface")

    # Explicit PCI addresses keep libvirt from assigning MMIO to other virtio devices.
    for device in devices:
        if device is disk or device is nic:
            continue
        if needs_pci_address(device):
            ET.SubElement(device, "address", type="pci")

    disk.attrib.pop("model", None)
    driver = disk.find("driver")
    if driver is not None:
        driver.attrib.pop("iothread", None)
        for threads in driver.findall("iothreads"):
            driver.remove(threads)
    use_transport(disk, "virtio-mmio")

    nic_model.set("type", "virtio")
    for rom in nic.findall("rom"):
        nic.remove(rom)
    use_transport(nic, "virtio-mmio")

    for tag in ("nvram", "loader", "firmware"):
        for element in os_config.findall(tag):
            os_config.remove(element)
    os_config.attrib.pop("firmware", None)
    ET.SubElement(os_config, "loader", type="rom", readonly="yes").text = str(firmware_path)

    # KubeVirt writes no GIC element, so libvirt picks the newest version the
    # host's KVM supports. A pinned version fails on hosts without it.
    features = domain.find("features")
    if features is not None:
        for acpi in features.findall("acpi"):
            features.remove(acpi)
    return ET.tostring(domain, encoding="unicode")


def stage_firmware(source: Path, shared_firmware: Path) -> None:
    shared_firmware.mkdir(exist_ok=True)
    shared_firmware.chmod(0o755)
    with tempfile.NamedTemporaryFile(dir=shared_firmware, delete=False) as pending:
        staged = Path(pending.name)
    try:
        shutil.copyfile(source, staged)
        staged.chmod(0o644)
        staged.replace(shared_firmware / source.name)
    finally:
        staged.unlink(missing_ok=True)
