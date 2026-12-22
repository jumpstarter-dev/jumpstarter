# PySerial Driver

`jumpstarter-driver-pyserial` provides functionality for serial port
communication.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-driver-pyserial
```

## Configuration

Example configuration:

```yaml
export:
  serial:
    type: jumpstarter_driver_pyserial.driver.PySerial
    config:
      url: "/dev/ttyUSB0"
      baudrate: 115200
      cps: 10  # Optional: throttle to 10 characters per second
```

To share a configuration across boards with different USB serial numbers, use a
filename glob such as `url: "usb-FTDI_Qualcomm*-if00-port0"`. A pattern without
a directory searches `/dev/serial/by-id`. You can also specify the directory,
as in `url: "/dev/ttyUSB*"`.

The pattern must match exactly one port. The driver keeps that path when it
reconnects. Set `check_present: false` if the port can appear after startup.
Patterns apply only to filenames. URLs such as `socket://host:1234?logging=debug`
pass through unchanged.

Example configuration to send commands to a MCU with DTR/RTS controlling boot process over serial port, with --no-output (fire-and-forget mode):

```yaml
export:
  serial:
    type: jumpstarter_driver_pyserial.driver.PySerial
    config:
      url: "/dev/ttyUSB0"
      baudrate: 115200
      disable_hupcl: true # Prevents MCU reset on each command/close.
      #cps: Avoid using cps when using --no-output.
```

Example configuration with power control: a power driver referenced as the
`power` child of the serial device enables the Ctrl-] x3 power-cycle hotkey in
`console` (the console stays attached while the board re-enumerates):

```yaml
export:
  serial:
    type: jumpstarter_driver_pyserial.driver.PySerial
    config:
      url: "/dev/ttyUSB0"
      baudrate: 115200
    children:
      power:
        ref: "power" # any power driver
  power:
    type: jumpstarter_driver_yepkit.driver.Ykush
    config:
      serial: "YK112233"
      port: "1"
```

Drivers that create their own console (QEMU, Renode, DUT Link, Corellium) wire
their power driver into it automatically, so the hotkey works there without
any configuration (QEMU: except in sidecar mode).

### Input during reconnection

While the serial source is known to be disconnected, input is discarded rather
than closing the console. A write interrupted by a recognized transport failure
may be partially delivered and is never retried. The first discarded input
during each outage logs a warning; input is not buffered or replayed.

This also applies to pipe and pexpect writers, which can lose input without a
send error.

### Config parameters

| Parameter      | Description                                                                                                                                          | Type  | Required | Default |
| -------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- | ----- | -------- | ------- |
| url            | The serial port to connect to, in [pyserial format](https://pyserial.readthedocs.io/en/latest/url_handlers.html)                                     | str   | yes      |         |
| baudrate       | The baudrate to use for the serial connection                                                                                                        | int   | no       | 115200  |
| check_present | Check if the serial port exists during exporter initialization, disable if you are connecting to a dynamically created port (i.e. USB from your DUT) | bool  | no       | True    |
| cps            | Characters per second throttling limit. When set, data transmission will be throttled to simulate slow typing. Useful for devices that can't handle fast input | float | no       | None    |
| disable_hupcl  | Disable HUPCL on POSIX systems to avoid toggling DTR/RTS on close (can prevent MCU reset on serial disconnect)                                       | bool  | no       | False   |
| always_on      | Keep the serial port open even when no clients are connected. When false (the default), the port is opened on first client attach and closed when the last client detaches, freeing it for other tools (e.g. esptool). When true, the port stays open from the first client attach until the lease ends, which can be useful to avoid HUPCL-triggered resets between client connections | bool  | no       | False   |

### NVDemuxSerial Driver

The `NVDemuxSerial` driver provides serial access to NVIDIA Tegra demultiplexed UART channels using the [nv_tcu_demuxer](https://docs.nvidia.com/jetson/archives/r38.2.1/DeveloperGuide/AT/JetsonLinuxDevelopmentTools/TegraCombinedUART.html) tool. It automatically handles device reconnection when the target device restarts.

The nv_tcu_demuxer tool can be obtained from the NVIDIA Jetson BSP, at this path: `Linux_for_Tegra/tools/demuxer/nv_tcu_demuxer`.

`NVDemuxSerial` uses the same client as `PySerial`, so `console`, `pipe`,
`--observe`, `release-console` and `console-status` described below work the
same way. `release` and `acquire` are not supported.

#### Multi-Instance Support

Multiple driver instances can share a single demuxer process by specifying different target channels. This allows simultaneous access to multiple UART channels (CCPLEX, BPMP, SCE, etc.) from the same physical device.

#### Configuration

##### Single channel example

```yaml
export:
  ccplex:
    type: jumpstarter_driver_pyserial.nvdemux.driver.NVDemuxSerial
    config:
      demuxer_path: "/opt/nvidia/nv_tcu_demuxer"
      # device defaults to auto-detect NVIDIA Tegra On-Platform Operator
      # chip defaults to T264 (Thor), use T234 for Orin
```

##### Multiple channels example

```yaml
export:
  ccplex:
    type: jumpstarter_driver_pyserial.nvdemux.driver.NVDemuxSerial
    config:
      demuxer_path: "/opt/nvidia/nv_tcu_demuxer"
      target: "CCPLEX: 0"
      chip: "T264"

  bpmp:
    type: jumpstarter_driver_pyserial.nvdemux.driver.NVDemuxSerial
    config:
      demuxer_path: "/opt/nvidia/nv_tcu_demuxer"
      target: "BPMP: 1"
      chip: "T264"

  sce:
    type: jumpstarter_driver_pyserial.nvdemux.driver.NVDemuxSerial
    config:
      demuxer_path: "/opt/nvidia/nv_tcu_demuxer"
      target: "SCE: 2"
      chip: "T264"
```

#### Config parameters

| Parameter      | Description                                                                                     | Type  | Required | Default                                                                   |
| -------------- | ----------------------------------------------------------------------------------------------- | ----- | -------- | ------------------------------------------------------------------------- |
| demuxer_path   | Path to the `nv_tcu_demuxer` binary                                                             | str   | yes      |                                                                           |
| device         | Device path or glob pattern for auto-detection                                                  | str   | no       | `/dev/serial/by-id/usb-NVIDIA_Tegra_On-Platform_Operator_*-if01`          |
| target         | Target channel to extract from demuxer output                                                   | str   | no       | `CCPLEX: 0`                                                               |
| chip           | Chip type for demuxer (`T234` for Orin, `T264` for Thor)                                        | str   | no       | `T264`                                                                    |
| baudrate       | Baud rate for the serial connection                                                             | int   | no       | 115200                                                                    |
| cps            | Characters per second throttling limit                                                          | float | no       | None                                                                      |
| timeout        | Timeout in seconds waiting for demuxer to detect pts; also bounds the first client attach         | float | no       | 10.0                                                                      |
| poll_interval  | Interval in seconds to poll for device reappearance after disconnect                            | float | no       | 1.0                                                                       |

#### Device Auto-Detection

The `device` parameter supports glob patterns for automatic device discovery:

```yaml
# Auto-detect any NVIDIA Tegra On-Platform Operator device (default)
device: "/dev/serial/by-id/usb-NVIDIA_Tegra_On-Platform_Operator_*-if01"

# Specific serial number
device: "/dev/serial/by-id/usb-NVIDIA_Tegra_On-Platform_Operator_ABC123-if01"

# Direct device path (no glob)
device: "/dev/ttyUSB0"
```

#### Auto-Recovery

When the target device restarts (e.g., power cycle), the serial device disappears and the demuxer exits. The driver automatically:

1. Detects the device disconnection
2. Polls for the device to reappear
3. Restarts the demuxer with the new device
4. Discovers the new pts path (which changes on each restart)

Attached clients stay connected while the device restarts: input sent in the meantime is discarded, and a `[reconnected]` line marks where output from the new pts begins.

#### Configuration Validation / Limitations

When using multiple driver instances, all instances must have compatible configurations:

- **demuxer_path**: Must be identical across all instances
- **device**: Must be identical across all instances
- **chip**: Must be identical across all instances
- **target**: Must be unique for each instance (no duplicates allowed)

If these requirements are not met, the driver will raise a `ValueError` during initialization.

## Usage

The PySerial driver provides the following CLI commands for interacting with serial ports:

### console

Start an interactive serial console with direct terminal access.
`start-console` is still accepted as an alias.

```bash
j serial console
```

**Hotkeys:**

- **CTRL+B x3**: Exit the console
- **CTRL+] x3**: Power cycle the board (when the serial device has a `power` child, see above; not with `--observe`)

The hotkeys also work while the console is still connecting, for example while
the exporter waits for a serial port that appears only once the board is
powered: CTRL+B x3 exits, and CTRL+] x3 power cycles the board, which also
powers on a board that is switched off. CTRL+] x3 is ignored while a power
cycle is still running, and CTRL+B x3 during a power cycle exits once the cycle
is done.

Keys typed while the console is connecting are sent once it has connected.
Starting a power cycle discards the keys still waiting to be sent, and until
the console has connected, keys it reads during the cycle are discarded too. A
connected console sends keys as they are typed, also during a power cycle.

Use `--observe` to attach in read-only (watch-only) mode. Observers receive
serial output but cannot write, so they can watch a session another client is
driving without interfering:

```bash
j serial console --observe
```

### pipe

Pipe serial port data to stdout or a file. Automatically detects if stdin is piped and enables bidirectional mode.

When stdin is used, commands are sent until EOF, then continues monitoring serial output until Ctrl+C.

Use `--no-output` for fire-and-forget mode: send stdin to serial and exit at EOF without reading serial output.

```bash
# Log serial output to stdout
j serial pipe

# Log serial output to a file
j serial pipe -o serial.log

# Send command to serial, then continue monitoring output
echo "hello" | j serial pipe

# Send commands from file, then continue monitoring output
cat commands.txt | j serial pipe -o serial.log

# Force bidirectional mode (interactive)
j serial pipe -i

# Append to log file instead of overwriting
j serial pipe -o serial.log -a

# Disable stdin input even when piped
cat data.txt | j serial pipe --no-input

# Fire-and-forget: send stdin to serial and exit at EOF (no serial output)
cat commands.txt | j serial pipe --no-output
```

#### Options

- `-o, --output FILE`: Write serial output to a file instead of stdout
- `-i, --input`: Force enable stdin to serial port (auto-detected if piped)
- `--no-input`: Disable stdin to serial port, even if stdin is piped
- `-a, --append`: Append to output file instead of overwriting
- `--no-output`: Disable serial output handling (stdin -> serial only, exits at EOF)
- `--observe`: Watch-only mode (read-only). Use when another session holds exclusive write access.
- `--retry-count N`: Retry attaching this many times while another client holds the console (default: 0)
- `--retry-interval SECONDS`: Seconds between attach attempts (default: 0.5)

Notes:

- `--no-output` cannot be combined with `--output` or `--append`.
- `--no-output` requires stdin input (piped stdin or `--input`).
- `--observe` cannot be combined with `--input` or `--no-output`.
- A read-only `pipe` attaches with `observe`. On an exporter whose serial
  driver has no `observe` (an older release, or the Corellium console) it falls
  back to `connect`, which has no write token there and is not coordinated
  with other sessions. `--observe` fails on such an exporter instead.

Exit with Ctrl+C.

### release / acquire

Close the underlying tty so another process on the exporter (typically a
flasher such as esptool) can open it, then reopen it. Attached clients (console, pipe)
stay connected: they see a pause, and input sent meanwhile is discarded.

```bash
j serial release
# ... flash the board with a tool that needs the tty ...
j serial acquire
```

From Python, `released()` does the same around a block, and re-acquires the tty
even if the block raises:

```python
with client.serial.released():
    client.flasher.flash(image)
```

## Serial console sharing and observe mode

The serial console fans out to multiple clients so that several holders of a
shared lease can attach to the same port at once. This pairs well with
[lease sharing](https://jumpstarter.dev/main/getting-started/guides/examples/lease-sharing.html):
the lease owner shares access, and everyone can watch the console while one
client drives it.

Access is coordinated by an exclusive **write token**:

- The first client to open an interactive session (`console` or `pipe` with
  input) acquires the write token and may write to the port. Taking the token
  clears the scrollback, so the writer sees only live output and observers
  that attach later replay only output from this session.
- Additional clients attach as **observers**, receiving all serial output
  (including a replay of recent scrollback on attach) but unable to write. A
  client observes when it passes `--observe`, or when a `pipe` has no stdin to
  forward (a plain logging/monitoring pipe never takes the write token, so it
  cannot lock out an interactive user).
- There is no silent fallback for interactive sessions: running `console` (or
  `pipe -i`) while another client holds the token fails with an error telling
  you to retry with `--observe`. Running an interactive command means you intend
  to type, so we surface the conflict instead of quietly dropping you to
  read-only.
- When the write-token holder disconnects, the token is released and another
  client may take it.

### release-console

Force-release the write token if the holder disconnected uncleanly and left it
stuck, freeing another client to take over writing:

```bash
j serial release-console
```

### console-status

Inspect the current session: whether the write token is held, how many
observers are attached, and how much scrollback is buffered:

```bash
j serial console-status
```

```console
Write token held: yes
Observers: 2
Total clients: 3
Reader running: True
Scrollback: 4096 bytes
```

With `always_on: false`, disconnecting or kicking the last client closes the
serial port and clears the scrollback. Closing the port can toggle DTR and
reset some boards unless `disable_hupcl` is set.

## API Reference

```{eval-rst}
.. autoclass:: jumpstarter_driver_pyserial.client.PySerialClient()
    :members: pexpect, open, stream, open_stream, close, release, acquire, released
```

### Examples

Using expect with a context manager

```{testcode}
with pyserialclient.pexpect() as session:
    session.sendline("Hello, world!")
    session.expect("Hello, world!")
```

Using expect without a context manager

```{testcode}
session = pyserialclient.open()
session.sendline("Hello, world!")
session.expect("Hello, world!")
pyserialclient.close()
```

Using a simple BlockingStream with a context manager

```{testcode}
with pyserialclient.stream() as stream:
    stream.send(b"Hello, world!")
    data = stream.receive()
```

Using a simple BlockingStream without a context manager

```{testcode}
stream = pyserialclient.open_stream()
stream.send(b"Hello, world!")
data = stream.receive()
```

```{testsetup} *
from jumpstarter_driver_pyserial.driver import PySerial
from jumpstarter.common.utils import serve

instance = serve(PySerial(url="loop://"))

pyserialclient = instance.__enter__()
```

```{testcleanup} *
instance.__exit__(None, None, None)
```
