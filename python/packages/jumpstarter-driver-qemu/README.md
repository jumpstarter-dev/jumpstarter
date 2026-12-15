# QEMU Driver

`jumpstarter-driver-qemu` provides functionality for interacting with QEMU
virtualization platform.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-driver-qemu
```

## Configuration

The defaults boot a UEFI cloud image: `qemu-system-<arch>` with KVM when the host can, a root disk,
a cloud-init CIDATA disk, one user-mode NIC and a VNC display. Everything else is configuration:

```yaml
export:
  qemu:
    type: jumpstarter_driver_qemu.driver.Qemu
    config:
      # every parameter is optional
      arch: x86_64
      mem: 2G
      disk_size: 20G
      hostfwd:
        ssh:
          hostport: 2222
          guestport: 22
```

### Configuration Parameters

| Parameter | Description | Type | Default |
| --- | --- | --- | --- |
| `arch` | Guest architecture; runs `qemu-system-<arch>` | str | exporter host architecture |
| `cpu` | CPU model passed to `-cpu` | str | `host` with KVM, otherwise `cortex-a57` (aarch64) or `qemu64,+ssse3,+sse4.1,+sse4.2,+popcnt` (x86_64) |
| `smp` | Number of virtual CPUs | int | `2` |
| `mem` | Guest memory, e.g. `4G` | str | `512M` |
| `disk_size` | Grow the root disk to this size before boot (shrinking is refused) | str | none |
| `hostname`, `username`, `password` | Guest hostname and user created through cloud-init | str | `demo`, `jumpstarter`, `password` |
| `default_partitions` | Files used for `root`, `bios`, `OVMF_CODE.fd` or `OVMF_VARS.fd` when nothing was flashed to them | dict | `{}` |
| `virtio_transport` | `pci`, or `mmio` for firmware that cannot enumerate PCI, such as the U-Boot that boots aboot images | str | `pci` |
| `hostfwd` | Forwarded TCP ports, each exposed as a child of the same name; entries take `hostport`, `guestport` and optionally `hostaddr` (default `127.0.0.1`) | dict | `{}` |
| `fls_version` | Download this `fls` release from GitHub for `oci://` flashing instead of using `fls` from `PATH` | str | none |
| `fls_allow_custom_binaries` | Allow `fls_custom_binary_url` | bool | `false` |
| `fls_custom_binary_url` | URL of a custom `fls` binary | str | none |
| `flash_timeout` | Seconds before an `oci://` flash is stopped | int | `1800` |
| `launcher_socket` | jumpstarter-exec socket used to run QEMU in a separate container; set by the ExporterSet QEMU provisioners | str | none |

With `virtio_transport: mmio` the disk and network devices are attached over
virtio-mmio and no cloud-init disk is attached. Power on refuses to start with
less than `4G` of memory in this mode, because the aboot device tree hardcodes
a 4G layout. `examples/exporter-aboot-aarch64.yaml` boots an
automotive-image-builder aboot image this way.

The driver exposes `power`, `flasher`, `console` and `vnc` children, an `ssh`
child when `/dev/vhost-vsock` is usable on the exporter, and one child per
`hostfwd` entry. A `hostfwd` entry named `ssh`, like the one in the example
above, replaces the VSOCK `ssh` child.

### More configuration

A machine that boots its own kernel, keeps several persistent disks, renders with the host GPU and
runs nested under KVM:

```yaml
export:
  qemu:
    type: jumpstarter_driver_qemu.driver.Qemu
    config:
      arch: aarch64
      qemu: /opt/qemu/bin/qemu-system-aarch64   # a custom build; default: qemu-system-<arch>
      accel: auto            # kvm | hvf | tcg; auto: KVM on Linux, HVF on macOS
      machine: virt,gic-version=3,highmem=on
      msix: auto             # on | off; auto turns it off only when KVM runs nested
      smp: 4
      mem: 6G
      storage_dir: /var/lib/machines/demo   # keep the disk images across restarts
      append: root=/dev/vda rw console=ttyAMA0
      cloud_init: false
      disks:                 # after root, in order: vdb, vdc, ...
        data: {size: 8G}
        log: {size: 4G, serial: log0}
      display: {gl: auto, xres: 1280, yres: 800, vnc_share: force-shared}
      backends:
        - {kind: netdev, type: socket, id: lan, mcast: "230.0.0.1:1234"}
        - {kind: audiodev, type: pa, id: snd0}
      devices:
        - {driver: virtio-net-pci, netdev: lan}
        - intel-hda
        - hda-micro,audiodev=snd0
      extra_args: [-rtc, base=utc]
```

| Option | Meaning |
|---|---|
| `qemu` | The QEMU binary. Unset runs `qemu-system-<arch>` from `PATH`. |
| `accel` | `auto`, `kvm`, `hvf` or `tcg`. `auto` picks KVM on Linux when `arch` is the host's, HVF on macOS when `arch` is the host's and `cpu` is unset or `host` (HVF only offers the host CPU), and TCG otherwise. |
| `machine` | The `-machine` value, with options. Unset is `virt` on aarch64 and `q35` on x86_64. |
| `msix` | MSI-X on every virtio-pci device, the driver's and those in `devices` alike (not those in `extra_args`). `off` sets `vectors=0`, falling back to legacy INTx, which an aarch64 guest under nested KVM needs: MSI-X injection into it hangs the boot at a random point. `auto` turns it off only for an aarch64 guest when KVM runs nested. |
| `nic` | The device of the user-mode network `hostfwd` forwards into: `virtio-net` (default), any QEMU NIC model for a guest without virtio drivers (`e1000`, `rtl8139`, `sungem`, ...), or `none`. |
| `root_interface` | The device the root disk is attached with: `virtio-blk` (default), or any block device such as `ide-hd`, `scsi-hd` or `nvme`, for firmware or a guest that cannot use virtio. |
| `append` | The kernel command line, for a direct kernel boot from the `kernel` (and optional `initrd`, `dtb`) partitions. |
| `disks` | Named disks after root. `size` creates a blank image (qcow2 unless `format` says otherwise). Also takes `interface` (`virtio-blk`, or any block device such as `nvme` or `scsi-hd`), `readonly`, `serial`, `bootindex` and `options`. Each disk is a flasher partition of its own name. |
| `storage_dir` | Where disk images live. Unset uses a temporary directory, which goes with the exporter. |
| `cloud_init` | Attach the NoCloud CIDATA disk that sets `hostname`, `username` and `password`. Default `true`. |
| `display` | `device` (unset: `virtio-gpu-pci`, or `virtio-gpu-gl-pci` with GL; `none` for no GPU), `gl` (`auto`, `on` or `off`: virgl through `egl-headless`; `auto` uses it when a render node can be opened where QEMU runs, which with `launcher_socket` is the runtime container), `rendernode`, `xres`/`yres`, `vnc_share`, and `vga`: the machine's own adapter placed by the machine (`-vga std`, `cirrus`, ...) instead of `device`, for firmware that only finds a card where its machine puts it. |
| `backends` | `-netdev`, `-chardev`, `-audiodev` and `-object`. Each is `kind`, `type`, `id`, and any further options. |
| `devices` | Further `-device`s: a mapping with `driver` and any properties, or a raw `-device` string. |
| `extra_args` | Appended to the command line unchanged, for anything not modelled. They bypass the device rules (`msix`), so put devices in `devices`. |
| `oci_layout`, `partition_map` | How `flash oci://...` places a multi-partition image; see below. |

In YAML a bare `on` or `off` is a boolean. `msix` and `display.gl` accept it either way. Every field is
checked when the driver is created, so unknown keys and invalid values are refused there rather than
reaching QEMU.

A direct kernel boot and UEFI firmware can both be present: then QEMU hands the kernel to the firmware,
which boots it only if it has an EFI stub. The ExporterSet provisioners inject UEFI firmware into
`default_partitions` when none are configured, so a provisioned machine that boots its kernel directly
sets `default_partitions` itself.

A machine with no virtio at all, such as a PowerPC Mac whose firmware and guest have no virtio
drivers, uses its own devices instead:

```yaml
export:
  qemu:
    type: jumpstarter_driver_qemu.driver.Qemu
    config:
      arch: ppc
      machine: mac99,via=pmu
      smp: 1                 # the machine's limit
      mem: 1G
      cloud_init: false
      root_interface: ide-hd
      nic: sungem
      hostfwd:
        ssh: {hostport: 2222, guestport: 22}
      display: {device: VGA}
```

Power-on starts QEMU paused and continues it once QMP and the console are attached, so the console
sees the firmware's first line. Headless means no local window: the driver passes `-display none` and
serves the picture on VNC.
It does not pass `-nographic`, which would also tell firmware such as OpenBIOS that there is no
display, so it would never draw on the GPU.

### Machines it has been checked against

Each booted from exporter-config YAML alone (QEMU 11.1, firmware shipped with QEMU, no guest OS) to
its firmware's prompt or banner on the driver's console or display:

| Machine | Configuration beyond `arch`/`machine` | Firmware reached |
|---|---|---|
| x86_64 `pc` | `root_interface: ide-hd`, `nic: e1000`, `display: {device: VGA}` | SeaBIOS, then iPXE with a DHCP lease |
| x86_64 `q35` | UEFI in `default_partitions` (`OVMF_CODE.fd`/`OVMF_VARS.fd`) | UEFI (BdsDxe) |
| x86_64 `microvm` | `virtio_transport: mmio`, `display: {device: none}` - no PCI | running |
| aarch64 `virt` (HVF) | UEFI in `default_partitions` | UEFI (BdsDxe) |
| arm `virt` | UEFI in `default_partitions` | UEFI (BdsDxe) |
| riscv64 `virt` | - | OpenSBI |
| loongarch64 `virt` | UEFI in `default_partitions` | UEFI (BdsDxe) |
| ppc `mac99,via=pmu` | `smp: 1`, `root_interface: ide-hd`, `nic: sungem`, `display: {device: VGA}` - no virtio | OpenBIOS, on the display |
| ppc64 `pseries` | - | SLOF |
| sparc64 `sun4u` | `smp: 1`, `root_interface: ide-hd`, `nic: ne2k_pci`, `display: {vga: std}` | OpenBIOS, on the display |
| s390x `s390-ccw-virtio` | `root_interface: virtio-blk-ccw`, `nic: virtio-net-ccw`, `display: {device: none}` - no PCI | s390-ccw boot loader |
| hppa `B160L` | `smp: 1`, `nic: tulip`, `display: {device: none}` | SeaBIOS-hppa |

## Flashing

Partitions are `root`, `bios`, `OVMF_CODE.fd`, `OVMF_VARS.fd`, `kernel`, `initrd`, `dtb`, plus one for
each named disk. Flash a file to one partition, or several at once:

```console
$ j qemu flasher flash ./disk.qcow2
$ j qemu flasher flash -t root:./disk.qcow2 -t kernel:./Image
```

An OCI image is flashed with [fls](https://github.com/jumpstarter-dev/fls). By default its disk layer
goes to `root`, or to the partition named with `--target`. A machine whose kernel, disks or firmware
ship as separate images in one artifact sets `oci_layout: partitions`. Then `flash oci://...` flashes
every partition the image annotates (`automotive.sdv.cloud.redhat.com/partition`, limited to
`default-partitions` when the manifest lists them), each to the partition of that name:

```yaml
      oci_layout: partitions
      partition_map: {rootfs: root, vbmeta: null}   # rename one, leave one out
```

It is all or nothing. An image with a partition the machine does not have, or two partitions that map
to one, fails before any disk is touched. The image is the machine's whole boot chain: `kernel`,
`initrd`, `dtb`, `bios` and the OVMF files that it does not carry are removed rather than left from an
earlier image, while named disks, which hold data, are kept. As with any VM's disk replacement, a
running machine is powered off before its disks are replaced and left off. This needs an fls with the
`extract` command.

## Extending

A driver for a particular kind of machine can subclass `Qemu`. YAML names it by its type like any
driver, and it takes the same configuration. Two seams carry behaviour that configuration cannot:

```python
from jumpstarter_driver_qemu.driver import Qemu, QemuFlasher, QemuPower


class MachinePower(QemuPower):
    async def _build_cmdline(self) -> list[str]:
        # Pass any -device through self.parent._device(), so msix reaches it.
        return [*await super()._build_cmdline(), *self.parent._device("virtio-balloon-pci")]

    async def _post_boot(self) -> None:
        # Runs after every power-on, once the console is live. Raising fails on()
        # and stops the VM.
        ...


class Machine(Qemu):
    power_class = MachinePower
    flasher_class = QemuFlasher   # or a subclass that accepts its own image formats
```

## API Reference

```{eval-rst}
.. autoclass:: jumpstarter_driver_qemu.driver.Qemu()
```
