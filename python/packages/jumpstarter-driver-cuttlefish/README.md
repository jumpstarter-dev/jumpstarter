# Cuttlefish Driver
<!-- pyml disable md011 -->

`jumpstarter-driver-cuttlefish` manages
[Android Cuttlefish](https://source.android.com/docs/devices/cuttlefish)
virtual devices through either the
[Host Orchestrator](https://github.com/google/android-cuttlefish) REST API or
the `cvd` CLI over a `jumpstarter-exec` launcher socket.
It provides full CVD (Cuttlefish Virtual Device) lifecycle management through
standard Jumpstarter interfaces: `VirtualPowerInterface` for on/off/cycle,
plus cuttlefish-specific operations (powerwash and restart).

For managed Kubernetes exporters, see the [Cuttlefish ExporterSet deployment guide](https://github.com/jumpstarter-dev/jumpstarter/blob/main/controller/internal/exporterset/provisioners/cuttlefish/README.md)
for service accounts/SCCs, network isolation, resource budgets, pinned images,
private VSOCK, storage access modes, and failure recovery.

## Installation

```{code-block} console
:substitutions:
$ pip3 install --extra-index-url {{index_url}} jumpstarter-driver-cuttlefish
```

### Prerequisites

- Host Orchestrator backend: a running Host Orchestrator (port 2080 by default)
- Exec backend: `cvd` in the runtime container and a reachable
  `jumpstarter-exec` launcher socket. The managed ExporterSet provisioner
  supplies the launcher.

## Host Setup

A `cvd-images` named volume mounted at `/home/vsoc-01/fetch` persists
fetched AOSP images across container restarts. Instance state (`/var/tmp/cvd`)
is deliberately kept ephemeral - restarting the container gives you a clean
slate with no orphaned instance directories.

```bash
# 1. Pull the orchestration image
podman pull us-docker.pkg.dev/android-cuttlefish-artifacts/cuttlefish-orchestration/cuttlefish-orchestration:stable

# 2. Create a named volume for AOSP images
podman volume create cvd-images

# 3. Start the container
#    --network=host: netsim and rootcanal bind to 127.0.0.1 inside the
#    container, so without host networking they'd be unreachable from
#    outside. Host networking shares the VM's network namespace directly.
#
#    Security note: --privileged + --network=host gives the container full
#    access to the VM's network stack. HO, netsim, and rootcanal have no
#    auth - only deploy on dedicated, non-public hosts.
podman run -d \
  --name cuttlefish-orchestrator \
  --restart=always \
  --privileged \
  --network=host \
  -v cvd-images:/home/vsoc-01/fetch:Z \
  -v /opt/cuttlefish:/opt/cuttlefish:Z \
  us-docker.pkg.dev/android-cuttlefish-artifacts/cuttlefish-orchestration/cuttlefish-orchestration:stable

# 4. Fix permissions
podman exec cuttlefish-orchestrator chown -R httpcvd:httpcvd /home/vsoc-01/fetch

# 5. Fetch AOSP images (one-time, ~2 minutes)
podman exec cuttlefish-orchestrator cvd fetch \
  --default_build=aosp-android-latest-release/aosp_cf_x86_64_auto-userdebug \
  --target_directory=/home/vsoc-01/fetch

# 6. Verify
curl -s http://localhost:2080/_debug/statusz  # should return 200
curl -s http://localhost:2080/cvds             # should return {"cvds":[]}
```

### Ports

After a CVD boots, the following ports are available on the host.
All per-instance ports use the same offset: `base + instance_num - 1`.

| Service | Base port | Instance 1 | Instance 2 |
|---------|-----------|------------|------------|
| Host Orchestrator | 2080 | 2080 (fixed) | 2080 (fixed) |
| ADB | 6520 | 6520 | 6521 |
| Netsim REST | 7681 | 7681 | 7682 |
| Rootcanal HCI | 7300 | 7300 | 7301 |

When using `instance_num > 1`, update the netsim `port` and the port in the
bt_peer `transport` in the exporter config to match.

### SSH tunnel (local development only)

For local development, when running the exporter on your workstation
instead of as a pod, tunnel ports from the VM. This works because
`--network=host` places netsim and RootCanal on the VM's loopback -
the tunnel's `localhost` target reaches them directly.

```bash
ssh -L 2080:localhost:2080 \
    -L 6520:localhost:6520 \
    -L 7681:localhost:7681 \
    -L 7300:localhost:7300 \
    fedora@<vm-ip> -p 22000 -N
```

In production, the exporter runs as a pod and the `host` config
points to the Cuttlefish VM's address directly - no tunnel needed.

### Resetting stale state

If CVDs get stuck or orphaned, clear stale state inside the container:

```bash
podman exec cuttlefish-orchestrator bash -c '
    rm -rf /var/tmp/cvd/[0-9]* /var/tmp/cvd/lock/* /tmp/cf_avd_* /tmp/vsock_*
    chown -R httpcvd:httpcvd /var/tmp/cvd/
'
```

Or restart the container - ephemeral `/var/tmp/cvd` means a restart is
equivalent to a full reset. Fetched images in the `cvd-images` volume
are preserved.

### Teardown

Delete CVDs when done to avoid accumulation:

```bash
j power off --destroy          # deletes the CVD
```

## Configuration

Example exporter config:

```yaml
export:
  cuttlefish:
    type: jumpstarter_driver_cuttlefish.driver.Cuttlefish
    config:
      host: localhost
      port: 2080
      instance_num: 1
      env_config:
        instances:
          - disk:
              default_build: /home/vsoc-01/fetch
        common:
          host_package: /home/vsoc-01/fetch
  netsim:
    type: jumpstarter_driver_netsim.driver.Netsim
    config:
      host: localhost
      port: 7681       # 7681 + instance_num - 1
  bt_peer:
    type: jumpstarter_driver_bt_peer.driver.BtPeer
    config:
      transport: "tcp-client:127.0.0.1:7300"    # 7300 + instance_num - 1
  power:
    ref: cuttlefish.power
  adb:
    ref: cuttlefish.adb
```

### Configuration Parameters

| Parameter       | Description                         | Type | Required | Default     |
| --------------- | ----------------------------------- | ---- | -------- | ----------- |
| scheme          | Host Orchestrator URL scheme, also used for the default `webrtc_url` | str | no | "http" |
| host            | Host Orchestrator hostname          | str  | no       | "localhost" |
| port            | Host Orchestrator HTTP port         | int  | no       | 2080        |
| group           | CVD group name used to find and address the CVD. HO auto-assigns a different group name (e.g. `cvd_1`); the driver tracks the assigned name internally. | str  | no       | "cvd"       |
| name            | CVD instance name within the group  | str  | no       | "1"         |
| instance_num    | CVD instance number (determines ADB/netsim/HCI ports). Must match HO's assigned slot. Pinning avoids drift (see `env_config` example). If a newly created CVD reports a different ADB port, power on deletes it and fails. | int  | no       | 1           |
| adb_server_port | ADB server port on the exporter     | int  | no       | 15037       |
| boot_timeout    | Seconds to wait for boot on power on; values above 600 also extend the creation timeout | int | no | 300 |
| env_config      | Default env_config for CVD creation | dict | no       | {}          |
| webrtc_url      | URL that `j cuttlefish webrtc` prints without `--forward`. When empty, `<scheme>://<host>:1080`. | str | no | "" |
| managed         | Managed ExporterSet Pod mode. Set by the ExporterSet provisioner together with the liveness state settings `health_state_path`, `runtime_id_path` and `health_ports`; requires exactly one instance in `env_config`. | bool | no | false |
| launcher_socket | Exec backend: `jumpstarter-exec` launcher socket shared with the Cuttlefish runtime container. When set, every operation runs `cvd` there instead of calling Host Orchestrator. Injected by the ExporterSet provisioner with `backend: exec`. | str | no | "" |
| cvd_user        | Exec backend: non-root user that runs `jumpstarter-exec serve` and its `cvd` children in the runtime container. Must match the owner of CVD state; Host Orchestrator uses `httpcvd`. | str | no | "" |
| webui_port      | Port of the in-Pod nginx vhost serving the WebRTC client page with a TURN-aware `/infra_config`. Creates a `webui` child when set. Injected by the ExporterSet provisioner with `webrtc_turn: true`. | int | no | 0 |
| turn_port       | Port of the in-Pod TURN relay carrying WebRTC media. Creates a `turn` child when set, and is also the local port `j cuttlefish webrtc --forward` binds. | int | no | 0 |
| images_dir      | Directory the CVD's images are loaded from, writable by the exporter. Enables flashing. Every `env_config` instance must set `disk.default_build` to it and load no image from elsewhere (`boot.build`, `boot.kernel`, `boot.bootloader`, `boot.android_efi_loader`, `disk.super`). Injected by the ExporterSet provisioner. | str | no | "" |
| images_volume_limit | Size limit in bytes of the volume holding `images_dir`; a flash stops before exceeding it. Injected by the ExporterSet provisioner. | int | no | 0 (no limit) |
| flash_idle_timeout | Seconds a flash waits for more image data before giving up | float | no | 120 |
| hmi             | The device's displays and input as an HMI of the [HMI interface](hmi.md) (an `hmi` child): a mapping of the HMI's options, `{}` for the defaults. Needs `jumpstarter-driver-cuttlefish[hmi]`. See [HMI](#hmi). | dict | no | unset |

This is a **composite driver** with three core children and three optional display children:

- **power** - `VirtualPowerInterface`: `j power on`, `j power off [--destroy]`, `j power cycle`
- **storage** - `FlasherInterface`: replaces partition images (see [Flashing](#flashing)); needs `images_dir`
- **adb** - ADB server for device communication
- **webui** - TCP endpoint for the WebRTC client page, when provisioned
- **turn** - TCP endpoint for the TURN relay, when provisioned
- **hmi** - the displays and input as a generic HMI, with the `hmi` option

The exporter config also typically includes sibling drivers:

- **netsim** (`jumpstarter-driver-netsim`) - virtual radio control (BLE, Wi-Fi, UWB) via netsim REST API
- **bt_peer** (`jumpstarter-driver-bt-peer`) - Bluetooth peer device via bumble + RootCanal HCI

Use `ref:` entries in the exporter config to expose children at the top level.

### Backends

The driver has two interchangeable backends behind the same exported methods:

- **Host Orchestrator (HTTP)**: the default. Operations are REST actions that
  return asynchronous operations; the driver waits on them. Works against any
  host running the orchestration image, in or outside the cluster.
- **cvd CLI over jumpstarter-exec**: selected when `launcher_socket` is set.
  Operations map one-to-one onto `cvd` subcommands run in the runtime container:
  `cvd load <env_config>` creates, `cvd fleet` lists, and `start`, `stop`,
  `restart`, `powerwash`, `powerbtn`, `remove` and `reset -y` do the rest.
  Inventory documents are normalized to the Host Orchestrator shape, so clients
  see the same `group`, `name`, `status` and `adb_port` fields. `list_operations`
  is unavailable because `cvd` runs synchronously.

The exec backend requires `managed: true` and is only supported inside a managed Pod, where the ExporterSet
provisioner stages `jumpstarter-exec` and the socket on a shared volume and does
not start Host Orchestrator at all; see the deployment guide linked above.

### WebRTC display

`j cuttlefish webrtc` prints the display URL. With `--forward` it makes that URL
usable from wherever the client runs, without any ingress to the exporter Pod:

```bash
j cuttlefish webrtc --forward
# WebRTC display: http://127.0.0.1:41235/devices/cvd_1-1-1/files/client.html
# TURN relay:     127.0.0.1:3478
# Press Ctrl+C to stop
```

Both the UI and a TURN listener are forwarded over the lease. The browser's
TURN allocation has a Pod-IP UDP relay candidate; the streamer's Pod-IP host
candidate sends media to it within their shared network namespace. Coturn
passes that media back to the browser over the forwarded TCP connection. The
TURN port cannot be remapped - `/infra_config` advertises
`turn:127.0.0.1:<turn_port>` and the browser has no way to learn a different one -
so the command fails if that local port is taken.
The display vhost accepts only local Host headers and same-origin browser
requests; native programs on the same computer can still use the local port.

This requires `webrtc_turn: true` on the ExporterSet; without it the driver has
no `webui`/`turn` children and the command says so.

### Flashing

A CVD boots from the image files in `images_dir` plus a per-instance overlay
that `cvd load` assembles over them. Flashing therefore replaces the files and
recreates the CVD rather than writing to a running device:

```bash
j cuttlefish storage flash -t boot:out/boot.img -t vendor_boot:out/vendor_boot.img
j cuttlefish power on
```

- **The running CVD stays until the new image is complete.** The image is
  written next to the old one while the CVD keeps running; only then is the
  CVD destroyed and the image renamed into place. Userdata starts empty on the
  next boot, as with `fastboot -w`. The device stays off until you power it
  on, and power on is refused while a flash is in progress.
- **Targets are the build's partition images**: `-t boot:...` replaces
  `boot.img`. Every target and every local file is checked before anything is
  written, and unknown names are rejected with the list of partitions the
  build has. `env_config` is not changed.
- **Sources** can be local files, streamed over the lease, or `http(s)://`
  URLs, which the exporter downloads itself without sending the image through
  the lease. gzip, xz, bz2 and zstd are detected and decompressed. Android
  sparse images, such as `super.img` from an Android CI `-img-` zip, are
  expanded to the raw image the CVD boots from.
- **Images stay sparse.** Runs of zeros, and an Android sparse image's
  don't-care blocks, are skipped rather than written, so a multi-GiB
  `super.img` that is mostly holes stays small on disk. Compress large
  images before uploading them; zeros still cross the lease otherwise.
- **A failed flash keeps the running CVD and the partition's previous
  image.** A source that sends nothing for `flash_idle_timeout` seconds is
  abandoned, and a flash that would exceed `images_volume_limit` stops before
  it fills the volume. With several targets, partitions flashed before the
  failing one stay replaced; flash them again or power on with the mix. A
  flash cancelled after its image is complete may leave the device off with
  the previous image.
- **Flashed images that do not boot leave a managed Pod usable.** In a managed
  Pod, power on fails with `cvd`'s error; once the runtime confirms the failed
  CVD is gone, the device stays off and the health probe keeps the Pod so you
  can flash again. When the pool's own images do not boot, the probe still
  replaces it.
- **Verified boot.** Cuttlefish's default bootloader is unlocked: it verifies
  `boot` against `vbmeta` and reports a failure, but boots the image anyway
  (`ro.boot.verifiedbootstate=orange`). Images need not be re-signed.

In managed ExporterSet Pods the provisioner sets `images_dir` and
`images_volume_limit`, and the flashed images live in the Pod's own volume, so
they never outlast the lease. Dumping images back is not supported.

### HMI

With the `hmi` option the device is also an HMI of the [HMI interface](hmi.md): its displays, touch, keyboard and
hard keys, for `j cuttlefish hmi view`, for a UI that knows the interface, and for tests.

```shell
pip install "jumpstarter-driver-cuttlefish[hmi]"
```

```yaml
export:
  cuttlefish:
    type: jumpstarter_driver_cuttlefish.driver.Cuttlefish
    config:
      webui_port: 2090   # both injected by the ExporterSet provisioner with webrtc_turn: true
      turn_port: 3478
      hmi: {}
```

```shell
j cuttlefish hmi info            # transports: webrtc; display display_0: 1080x600; pointer: touch, 10 contacts ...
j cuttlefish hmi view            # both displays in a browser page, through the lease
j cuttlefish hmi tap 540 300
j cuttlefish hmi key HOME
```

**The picture is the device's own WebRTC streamer.** Cuttlefish's host already encodes every display for it, so the
HMI has the interface's `webrtc` transport and no framed stream: nothing is encoded twice, and nothing runs in the
guest (scrcpy's encoder would cost a virtual machine what a host encoder does not). A viewer's peer connection goes
to the streamer through the Pod's TURN relay; the HMI's `webrtc()` stream carries the signaling and `webrtc_relay()`
the relay's packets, so nothing but the lease is needed. `video()` is refused and nothing is recorded. Each display
is a video track (VP8), the device's sound an audio track, and `hmi_info()["displays"]` lists the displays with
their sizes. Those come from the device's inventory (`get_cvd`), which has them as soon as the device runs, so
`j cuttlefish hmi tap X Y` works right after `power on`, before any viewer has connected; what the streamer itself
registered with says which displays there are once something has connected to it.

**The exporter translates the signaling, and checks it first.** A viewer speaks the interface's messages (`ready`,
`answer`, `candidate`); the exporter turns them into the operator's (`request-offer`, `answer`, `ice-candidate`) on a
polled connection of the operator on `webui_port`. The streamer aborts, and stops the whole virtual device, on a
client candidate that is not an object with its `candidate`, `sdpMid` and `sdpMLineIndex`. No message of a viewer is
forwarded as it is: the interface checks every field, completes the candidate from the offer, and the driver builds
the operator's message from that alone.

**Input goes through the exporter.** The interface keeps input on its `input()` stream, so the exporter holds a peer
connection of its own to the streamer (`aiortc`), which answers every media section as `inactive` and keeps the data
channels: touches and keys go to `input-channel`, hard keys to `device-control`. It is made when the HMI is first
used and closed with it; in a managed Pod it reaches the streamer directly, with no relay.

| It declares | |
| --- | --- |
| Transports | `webrtc` (VP8, audio, through the relay when `turn_port` is set); no framed stream |
| Displays | the ones the device registered (`display_0`, `display_1`, ... with their sizes) |
| Pointer | touch, absolute, 10 contacts; an event names its display |
| Keyboard | the key codes the streamer maps (letters, digits, punctuation, modifiers, arrows, navigation, keypad, F1-F12); no typed text |
| Hard keys | Back, Home, Menu, Volume down, Volume up, each `short`, `long`, `down` and `up` (Power only when `hard_keys` lists it) |

| `hmi` option | Default | |
| --- | --- | --- |
| `control` | `true` | `false`: view-only. The exporter then makes no connection of its own and needs no `aiortc`. |
| `hard_keys` | the five above | The buttons a UI draws; list `POWER` to have it. |
| `displays` | the device's (its inventory, then its streamer) | Replace what the device says of its displays (`[{id: display_0, label: Cluster, width: 1080, height: 600}]`). |
| `operator_url` | `http://127.0.0.1:<webui_port>`, else the device's `webrtc_url`, else `<scheme>://<host>:1080` | The operator whose polling API is the device's signaling. |
| `operator_verify` | `true` | Check the operator's certificate (`false` for a standalone host's self-signed one). |
| `input_relay` | `false` | Make the exporter's input connection through the operator's ICE servers. Only for an exporter outside the device's network namespace. |
| `session_interval_s` | `2` | The least time between two connections to the streamer (a viewer's session or the exporter's own): one begins this long after the last began and after the last ended. A connection that comes sooner waits its turn, up to 10 seconds, and is refused after that. `0`: no spacing. |
| `max_webrtc_sessions`, `idle_stop_s`, `start_timeout_s`, `stop_deadline_s` | 4, 60, 25, 6 | As for every HMI. |

**The exporter spaces out connections to the streamer.** The streamer does not survive clients that come and go in
quick succession: three sessions opened and closed within about three seconds were seen to abort it, and the virtual
device stopped. Whatever a client does, the exporter lets a connection to the streamer begin only
`session_interval_s` after the last one began and ended; `status()["device"]["spacing"]` counts the ones that waited
and the ones that were refused.

The options of a framed stream (`codec`, `max_size`, `bit_rate`, `max_fps`) are refused. The device's rotary input,
its mouse, text typing and the other data channels of the streamer (camera, sensors, location, Bluetooth) are not
part of the HMI.

## Usage

### CLI

```bash
# Power on (creates CVD if none exists, starts if stopped)
j power on

# Power off (stops CVD, keeps state)
j power off

# Power off and delete CVD entirely
j power off --destroy

# Power cycle
j power cycle

# Health check
j cuttlefish status

# List all CVDs
j cuttlefish list

# Forward the provisioned display and TURN relay until Ctrl+C
j cuttlefish webrtc --forward

# Get this CVD's details
j cuttlefish get

# Restart the CVD
j cuttlefish restart

# Factory reset
j cuttlefish powerwash

# Simulate power button press
j cuttlefish powerbtn

# Replace a partition image (destroys the CVD; power on afterwards)
j cuttlefish storage flash -t boot:boot.img

# List running operations
j cuttlefish ops

# Wait for boot (--timeout 0, the default, uses boot_timeout)
j cuttlefish wait-boot

# Delete all CVDs and clean up stale state
j cuttlefish reset
```

The display command requires the CVD to be powered on and its WebRTC device ID
to be present in inventory. Only one `--forward` using a given `turn_port` can run
on a workstation at a time. Concurrent displays require ExporterSets with
different `turn_port` values; `--ui-port` changes only the local UI port.

### Python API

```python
from jumpstarter.common.utils import serve
from jumpstarter_driver_cuttlefish.driver import Cuttlefish

driver = Cuttlefish(
    host="localhost",
    port=2080,
    env_config={
        "instances": [{"disk": {"default_build": "/home/vsoc-01/fetch"}}],
        "common": {"host_package": "/home/vsoc-01/fetch"},
    },
)
with serve(driver) as client:
    # Check Host Orchestrator is reachable
    print(client.status())  # "OK"

    # Power on (creates CVD from env_config)
    client.power.on()

    # List CVDs
    cvds = client.list_cvds()
    print(cvds)

    # Cleanup
    client.power.off(destroy=True)
```

## Architecture

```text
+------------+     gRPC      +----------------+    HTTP     +------------------+
| jmp shell  |-------------->| Exporter       |------------>| Host             |
| (client)   |               |  +- cuttlefish |  :2080      | Orchestrator     |
|            |               |  |  +- power   |             |                  |
|            |               |  |  +- storage |             |  cvd create/     |
|            |               |  |  +- adb     |             |  start/stop      |
|            |               |  +- netsim ----|-- :7681 -->|  netsim REST     |
|            |               |  +- bt_peer ---|-- :7300 -->|  rootcanal HCI   |
+------------+               +----------------+             +--------+---------+
                                                                     |
                                                                     v
                                                            +------------------+
                                                            | Cuttlefish VM    |
                                                            | (Android guest)  |
                                                            |  ADB :6520       |
                                                            +------------------+
```

With the Host Orchestrator backend, the driver is a thin REST client that
translates Jumpstarter driver calls into Host Orchestrator API requests.
Long-running operations (create, start, stop, delete) are handled
asynchronously - the driver polls the `/operations/<name>/:wait` endpoint until
completion or timeout.

`power.on()` waits for full boot by default (`boot_timeout=300`). It polls
`adb connect` + `adb devices` until the device is online, then waits for
`sys.boot_completed=1`. Set `boot_timeout: 0` to skip the wait.
For slow nested hosts, a value above 600 also extends the `cvd load` timeout,
because that command waits for boot before returning.

### CVD Build Sources

The `env_config` supports two build source formats in `disk.default_build`:

- **Android CI**: `@ab/<branch>/<target>` - fetches images from Android Build servers.
  Example: `@ab/aosp-android-latest-release/aosp_cf_x86_64_auto-userdebug` (AAOS)
- **Local path**: `/path/to/android/build` - uses pre-fetched images on the host.

## API Reference

### Driver

```{eval-rst}
.. autoclass:: jumpstarter_driver_cuttlefish.driver.Cuttlefish()
   :members:
```

### Client

```{eval-rst}
.. autoclass:: jumpstarter_driver_cuttlefish.client.CuttlefishClient()
   :members:
```
