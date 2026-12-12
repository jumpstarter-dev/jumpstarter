# QEMU Driver
<!-- pyml disable md011 -->

`jumpstarter-driver-qemu` provides functionality for interacting with QEMU
virtualization platform.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-driver-qemu
```

## Configuration

Example configuration:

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

## HMI

With the `hmi:` option a QEMU machine is also an HMI of the generic HMI interface (see `jumpstarter-driver-hmi`): its display as a video stream, and a pointer and a keyboard that reach the guest. It needs the `hmi` extra, which adds `jumpstarter-driver-hmi`, Pillow and PyAV (whose libx264 encodes the stream); a machine without the option imports none of them.

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} "jumpstarter-driver-qemu[hmi]"
```

```yaml
export:
  qemu:
    type: jumpstarter_driver_qemu.driver.Qemu
    config:
      hmi: {}            # the defaults
      # hmi:
      #   hid: virtio
      #   max_fps: 30
      #   h264_crf: 28     # smaller and coarser than the default 23
      #   codec: mjpeg     # JPEGs instead of H.264
```

The machine gets an `hmi` child next to `power`, `flasher`, `console` and `vnc`. The stream starts with the first viewer and needs the machine to be powered on; powering it off ends the stream, and a viewer that comes back after the next power on starts it again.

```shell
j qemu power on
j qemu hmi view          # a local web page with the picture, the mouse and the keyboard
j qemu hmi info
```

### What it declares

| | |
| --- | --- |
| Codec | H.264 by default, encoded on the exporter (High profile, Annex-B, one access unit a picture), and recorded like any H.264 stream. MJPEG (every picture one JPEG) when asked for with `codec: mjpeg` or `start(codec="mjpeg")`, and on an exporter that has no H.264 encoder, where it is the only codec declared; MJPEG is not recorded, and `hmi_info()["recording"]` says so. |
| Pointer | A mouse: absolute positions, the left, middle and right buttons, a wheel. No relative motion. (A horizontal turn is sent as the VNC protocol's buttons 6 and 7, which QEMU 10.2 was not seen to pass on to the guest; a vertical one is.) |
| Keyboard | The 104 keys of a PC keyboard and `IntlBackslash`, by their W3C `KeyboardEvent.code`, and text typed in the US layout (printable ASCII, new line and tab). A character outside that is refused before anything is typed. |
| Hard keys | None. |
| Quality | Not adjustable: the picture is the display at its own size, at a constant quality. |

### Options

The options of `hmi:` are those of every HMI (see `jumpstarter-driver-hmi`: `control`, `idle_stop_s`, `stall_s` and the others) and these:

| Option | Default | |
| --- | --- | --- |
| `hid` | `usb` | The input devices the machine is started with: `usb`, `virtio` or `none` (see below). |
| `codec` | `h264` | `h264` or `mjpeg`. `hmi_info()["codecs"]` lists what the exporter can make: `h264` is there only if its PyAV has libx264. |
| `max_fps` | `30` | The most pictures encoded a second, 1 to 60, in either codec. A still screen sends none. QEMU refreshes its display about 30 times a second, so more gains little; lower it for MJPEG on a slow link. |
| `h264_crf` | `23` | H.264: libx264's constant rate factor, 0 (lossless) to 51 (smallest). The quality is constant; the bit rate is what the screen needs. |
| `idr_interval_s` | `2` | H.264: seconds between key pictures while pictures are produced. A viewer that needs one sooner (it joined, or lost a picture) is given one at once, also of a still screen. |
| `jpeg_quality` | `80` | MJPEG: the JPEG quality of a picture, 1 to 95. |

`max_size` and `bit_rate` are refused: the picture is encoded at the display's size and at a constant quality, not at a bit rate.

### Input devices

The driver starts QEMU with `-nodefaults`, so the machine has no keyboard and no pointer unless the HMI gives it some. `hid` chooses them, and takes effect at the next power on:

| `hid` | Devices | The guest needs |
| --- | --- | --- |
| `usb` | `qemu-xhci`, `usb-kbd`, `usb-tablet` | USB HID, which firmware (SeaBIOS, OVMF), boot loaders and every common guest system have. |
| `virtio` | `virtio-keyboard-pci`, `virtio-tablet-pci` (the `-device` forms with `virtio_transport: mmio`) | The virtio input drivers: Linux has them, firmware and boot loaders generally do not. |
| `none` | none | Nothing. The HMI is view only: it declares no input and `input()` is refused. |

The pointer is a tablet in both cases, an absolute device, so a position in the picture is the same position on the guest's screen.

### How it works

The exporter is a client of QEMU's own VNC server, on the unix socket the `vnc` child exports (as a shared session, so a VNC client of the lease can be connected at the same time). QEMU sends what changed on the screen when it changes; the exporter keeps the framebuffer, encodes it after a change, at most `max_fps` times a second, and publishes that as the HMI's stream. A still screen is not encoded at all; when a viewer then needs a key picture (it has just joined), the exporter makes one of the framebuffer as it is. Pointer and key events go back on the same connection, and QEMU hands them to the guest's input devices. Keys are sent by scancode (QEMU's extended key event), so they are the physical keys whatever keyboard layout QEMU was started with.

VNC rather than QMP `screendump`: a screendump has to be polled and is written to a file that both the exporter and QEMU must see, which they do not in sidecar mode; VNC is event driven and one connection carries the picture and the input.

QEMU cannot encode video, so the exporter does. H.264 is the HMI interface's standard codec: every viewer decodes it, it is recorded, and a screen that changes a little costs a little. It is encoded with libx264 through PyAV (`veryfast`, `zerolatency`: no B-frames, nothing held back, one access unit out for every picture in), with SPS and PPS in front of every key picture. MJPEG remains for an exporter without the encoder (PyAV is not installed, or was built without libx264: PyAV's own wheels for Linux and macOS on x86-64 and arm64 have it) and for a viewer that asks for it; a JPEG needs only Pillow.

### Limits

* The picture is whatever the guest has drawn on QEMU's display. Until the guest initializes a display device, it is QEMU's placeholder (a message that the display is not initialized yet).
* The display device the driver gives the machine is `virtio-gpu-pci`: firmware and guests without a driver for it draw nothing on it.
* Text is typed as key presses in the US layout: a guest that uses another layout gets other characters.
* H.264 pictures have even sizes: a display with an odd width or height is encoded without its last column or row, and the codec line names that size (MJPEG shows it whole).
* The exporter's CPU encodes. Measured on the machine this was written on (an Apple M-series laptop, libx264 `veryfast`, one picture): at SeaBIOS's 720x400 about 1 ms when a line of text changed and 2.5 ms for a key picture; at 1920x1080 about 2.5 ms when a line changed, 9 ms for a key picture and 11 ms when the whole screen changed. A slower exporter with a large, busy display may want a lower `max_fps`.
* The quality is not adjustable while streaming and does not follow the network. For a slow link raise `h264_crf` or lower `max_fps`. Only H.264 is recorded.
* There is no sound: the HMI's framed stream carries none yet, and QEMU's audio is not captured.
* The VNC server has no password (it is a unix socket of the exporter): the HMI refuses one that asks for authentication.

## API Reference

```{eval-rst}
.. autoclass:: jumpstarter_driver_qemu.driver.Qemu()
```
