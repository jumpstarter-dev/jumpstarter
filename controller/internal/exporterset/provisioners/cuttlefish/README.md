# Cuttlefish ExporterSets

Each exporter owns one CVD. The managed backend uses Host Orchestrator over
HTTP inside the Pod, crosvm with private userspace VSOCK, and netsim Bluetooth.
The standalone Python driver continues to support externally managed HTTP hosts.
`parameters.backend: exec` selects the cvd CLI backend described below.

## Workload admission and networking

The ExporterSet controller watches only the namespace of its Jumpstarter
installation. Install a dedicated Jumpstarter instance in `cuttlefish-lab`
and enable its `cuttlefish.jumpstarter.dev` provisioner before applying the
examples below. The VirtualTargetClass, ExporterSet, workload service account
and any image PVC must all be in that installation namespace. Creating a
separate workload namespace alone does not make the controller watch it.

Create a dedicated service account in the ExporterSet namespace and set
`parameters.service_account_name` to its name. `default` is rejected. The Pod
does not mount a Kubernetes API token. `runtime_privileged: true` is required;
`false` is rejected until device permissions and capabilities are supported.

On Kubernetes, create the namespace and workload account. If Pod Security
Admission is enabled, the namespace must permit privileged workloads; the
`baseline` and `restricted` profiles reject this Pod. For a dedicated test
namespace:

```sh
kubectl create namespace cuttlefish-lab
kubectl label namespace cuttlefish-lab pod-security.kubernetes.io/enforce=privileged
kubectl -n cuttlefish-lab create serviceaccount cuttlefish-runtime
```

This namespace setting permits privileged workloads for every account in that
namespace, including the Jumpstarter controller, routers and telemetry. Use a
dedicated installation for Cuttlefish pools and restrict who can create workloads
there. Other admission policies
must also allow the Pod's privileged containers, hostPath devices and container
UIDs. The workload account needs no Kubernetes API permissions. Nodes must expose
the required KVM and networking devices; VM-based nodes need nested virtualization.
The cluster must support native sidecar containers: the runtime init containers
use `restartPolicy: Always`.
See [Kubernetes Pod Security Admission](https://kubernetes.io/docs/concepts/security/pod-security-admission/).

Select prepared nodes explicitly: the runtime image and Android build target
must match `kubernetes.io/arch` (`amd64` for the x86_64 example below).
Label prepared nodes `jumpstarter.dev/cuttlefish=true` and reserve them with
the `jumpstarter.dev/kvm:NoSchedule` taint. Both the selector and toleration
are required for this placement scheme: a toleration alone does not select a
node. HostPath character-device checks happen after scheduling and cannot
redirect a Pod to a node with working devices.

By default, the runtime binds the node's KVM, vhost-net and tun devices using
hostPath. The runtime's host-resource service can change device ownership on
those host inodes; use dedicated nodes for this mode. When a device plugin
supplies a device, set `parameters.device_resources` for that device and request
its advertised extended resource in `scheduling.resources.limits`. For example,
with a plugin advertising `devices.kubevirt.io/kvm`:

```yaml
parameters:
  device_resources:
    kvm: devices.kubevirt.io/kvm
scheduling:
  resources:
    limits:
      devices.kubevirt.io/kvm: "1"
```

This removes only the KVM hostPath volume and mount; `tun` and `vhost-net`
remain hostPath unless also mapped to resources supplied by your plugin.
Merge these entries into the complete example below. Map all three devices
to omit all device hostPath binds. Verify that the plugin injects each device
at the expected path and that the chosen container runtime does not bind the
host inode; declaring a resource alone is not proof of device isolation.

On OpenShift, a cluster administrator must grant that workload account access
to an SCC permitting privileged containers, hostPath devices, and the UIDs used
by **all** containers, including image copy/fetch and permission init containers.
For initial testing, a scoped grant to the built-in privileged SCC is:

```sh
oc -n cuttlefish-lab create serviceaccount cuttlefish-runtime
oc adm policy add-scc-to-user privileged -z cuttlefish-runtime -n cuttlefish-lab
```

This grant is for the workload account, not the ExporterSet controller. Merely
setting `runtime_privileged` cannot grant SCC admission. Check the admitted Pod's
`openshift.io/scc` annotation, completion of init containers, and an actual guest
boot. A server-side dry run only establishes admission, not device access.
See [OpenShift SCC documentation](https://docs.redhat.com/en/documentation/openshift_container_platform/4.19/html/authentication_and_authorization/managing-pod-security-policies).

The controller creates and reconciles an ExporterSet-owned NetworkPolicy before
creating workloads. It denies Pod ingress, including Host Orchestrator, nginx,
ADB and simulator listeners, while leaving outbound exporter connections and
same-Pod loopback traffic available. Deploy with a CNI that enforces NetworkPolicy.
Other policies must not grant ingress to these Pods: Kubernetes allow rules are
additive. Verify denial from a second Pod, using the actual runtime image;
loopback addresses in driver configuration do not change the server's listeners.
NetworkPolicy does not isolate privileged containers from their node.

Controllers deployed outside the operator also need `get,list,watch,create,update,patch`
on `networking.k8s.io/networkpolicies`. The operator supplies these permissions.
Existing Pods must be drained and replaced to receive the isolation label,
service account, runtime marker and managed driver configuration.

## Configuration and resource allocation

The provisioner requires exactly one Cuttlefish driver and one
`env_config.instances` entry. It pins the managed endpoint to
`http://127.0.0.1:2081` and `instance_num` to 1; a template that sets different
values is rejected. The upstream image fixes Host Orchestrator to 2081 behind
nginx on 2080, and all containers share the Pod network namespace, so the netsim
and bt_peer drivers are pointed directly at the simulators on loopback ports
7681 and 7300.

Guest defaults are 4 CPUs and 8192 MiB. Runtime memory requests default to the
**effective** guest memory plus `runtime_memory_overhead_mb` (2048 MiB by default).
Explicit requests and limits must cover that budget. Increase the overhead for
larger simulator workloads. Guest values in driver `env_config` take precedence
over `vm_cpus` and `vm_memory_mb` when calculating the budget. CPU requests default
to guest CPUs, or to an explicit CPU limit; CPU overcommit remains configurable.

`create_cvd()` in managed mode accepts only the exact configured `env_config`,
checks the entire Host Orchestrator inventory, and serializes creation with other
lifecycle operations. Destroy the existing CVD before creating another. This
prevents alternate API payloads or concurrent calls from exceeding the configured
instance count and memory budget. Arbitrary template code and driver imports are
administrator-controlled; they are not a security boundary against a malicious
cluster administrator.

## VSOCK and Bluetooth compatibility

Managed configuration sets:

```yaml
env_config:
  netsim_bt: true
  instances:
    - vm:
        crosvm:
          vhost_user_vsock: "true"
```

The string value is required by the upstream configuration schema. The runtime
and guest must support that backend. The provisioner does not mount
`/dev/vhost-vsock`; each Pod has private runtime files and Unix sockets. A
privileged runtime still has broad node access, so this is not containment of a
compromised runtime. QEMU, gem5, disabled userspace VSOCK, and standalone RootCanal
(`netsim_bt: false`) are rejected for this managed backend. The referenced
upstream standalone RootCanal proxy does not propagate the userspace VSOCK flag.

Before approving a runtime/build pair, boot two Pods on the same node using the
default identical guest CID, verify their generated configuration and private
`vhost.socket`/`vm.vsock` paths, and exercise netsim plus Bluetooth peer traffic
in both leases. Stop one guest and verify the other remains usable. Source/unit
tests cannot establish compatibility of a mutable image tag or guest build.

### A guest that uses the controller simulator of another device

`parameters.bluetooth_controller: remote` makes a class of guests that have no
Bluetooth simulator in their Pod. The guest's own Bluetooth stack then uses the
simulator of another Cuttlefish device, as one more of its hosts: the two
devices are on one simulated air, each with its own address, and pair with each
other as two real devices do. The default is `local`.

With `remote`, the provisioner:

- pins `env_config.netsim_bt: false` and `env_config.netsim_uwb: false`, so
  neither netsim nor a standalone RootCanal starts in the Pod (UWB falls back to
  the stand-alone simulator). The VSOCK concern above does not apply: there is
  no RootCanal process to configure;
- adds `rootcanal_instance_num: 2` to the flag presets of the runtime before any
  guest can be created (`/usr/lib/cuttlefish-common/etc/cvd_config/cvd_config_*.json`
  and the same files of the fetched build). `cvd load` has no key for that flag,
  but `assemble_cvd` takes flag defaults from the preset the build names. The
  runtime fails to start when it finds no preset to carry the flag;
- leaves the netsim and HCI ports out of the health check, and rejects the
  `Netsim` and `BtPeer` drivers, which have nothing to talk to.

Cuttlefish then connects the guest's HCI (H4, one TCP stream) to
`127.0.0.1:7301` and tries once a second until something listens there. A driver
in the exporter must listen on that port and carry the stream to the other
device's simulator: `jumpstarter_driver_bluetooth.driver.Bluetooth` with
`link: remote-controller` (or `BluetoothRemoteController` by itself), whose
`requires` port a forward of the lease joins to the `provides` port of a
`link: controller-port` on the other device (see the README of
`jumpstarter-driver-bluetooth`). Do not point a plain `requires` port at 7301:
Cuttlefish stops the whole device when that stream is cut.

Android does not finish booting without a controller, so the device with the
simulator must be powered on first, and `power on` of a `remote` guest fails
when no controller appears in time.

```yaml
kind: VirtualTargetClass
spec:
  provisioner: cuttlefish.jumpstarter.dev
  parameters:
    bluetooth_controller: remote
```

## Image PVCs and reproducibility

Exactly one image source is required: set either `fetch_images: true` or
`image_volume_claim`. Setting both, or neither, is rejected. Fetching downloads
`default_build` into each Pod; a claim provisions from a prewarmed PVC:

```yaml
# Fetch per Pod.
parameters:
  fetch_images: true
  default_build: "<android-build-id>/aosp_cf_x86_64_auto-userdebug"
```

```yaml
# Prewarmed PVC. default_build is unused; the images come from the claim.
parameters:
  image_volume_claim: cuttlefish-images
```

A prewarmed image PVC is mounted read-only, then copied into a private writable
`emptyDir`. It remains a Pod volume after the init container exits. Read-only
mounting does **not** change the PVC's access mode or remove attachment constraints.

For a pool spanning nodes, use storage supporting ReadOnlyMany or ReadWriteMany
with the required topology. For ReadWriteOnce, keep readers on one compatible
node; ReadWriteOncePod permits only one Pod. Alternatively fetch images per Pod.
See [Kubernetes access modes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/#access-modes).

Use an immutable runtime manifest digest and Android build ID for
repeatable replacements. This example is a template: substitute verified values
from a tested pair; the placeholders are not a published compatibility claim.
Pin the exporter image built with this provisioner/driver change too.

```yaml
apiVersion: virtualtarget.jumpstarter.dev/v1alpha1
kind: VirtualTargetClass
metadata:
  name: cuttlefish
  namespace: cuttlefish-lab
spec:
  provisioner: cuttlefish.jumpstarter.dev
  parameters:
    service_account_name: cuttlefish-runtime
    runtime_privileged: true
    fetch_images: true
    default_build: "<android-build-id>/aosp_cf_x86_64_auto-userdebug"
    vm_cpus: 4
    vm_memory_mb: 8192
    runtime_memory_overhead_mb: 2048
  images:
    runtime:
      image: "us-docker.pkg.dev/android-cuttlefish-artifacts/cuttlefish-orchestration/cuttlefish-orchestration@sha256:<runtime-manifest-digest>"
    exporter:
      image: "quay.io/jumpstarter-dev/jumpstarter@sha256:<exporter-manifest-digest>"
  scheduling:
    nodeSelector:
      kubernetes.io/arch: amd64
      jumpstarter.dev/cuttlefish: "true"
    tolerations:
      - key: jumpstarter.dev/kvm
        operator: Exists
        effect: NoSchedule
    resources:
      requests:
        cpu: "4"
        memory: 10Gi
      limits:
        memory: 10Gi
```

The class carries the provisioner parameters and images; the drivers live in the
ExporterSet template. Use `ExitAndReplace`, and keep `env_config.instances` to a
single entry. The provisioner fills in the managed endpoints, so the driver
configuration below only needs what it overrides:

```yaml
apiVersion: virtualtarget.jumpstarter.dev/v1alpha1
kind: ExporterSet
metadata:
  name: cuttlefish
  namespace: cuttlefish-lab
spec:
  minReplicas: 0
  maxReplicas: 4
  minAvailableReplicas: 1
  recycleStrategy: ExitAndReplace
  virtualTargetClassName: cuttlefish
  selector:
    matchLabels:
      device: cuttlefish
  template:
    metadata:
      labels:
        device: cuttlefish
    spec:
      drivers:
        - name: cuttlefish
          type: jumpstarter_driver_cuttlefish.driver.Cuttlefish
          config:
            env_config:
              instances:
                - vm:
                    cpus: 4
                    memory_mb: 8192
        - name: netsim
          type: jumpstarter_driver_netsim.driver.Netsim
        - name: bt_peer
          type: jumpstarter_driver_bt_peer.driver.BtPeer
```

Record both the resolved runtime image digest and the guest `fetcher_config.json`
with validation results. A prewarmed PVC needs the same build provenance.

## Flashing during a lease

The pool's build is the image every Pod starts with; a lessee can replace
partitions with `j cuttlefish storage flash -t boot:boot.img` and power on
again. See the driver's README for the flashing semantics. The provisioner
prepares each Pod for it:

- the exporter mounts the image volume (`/home/vsoc-01/fetch`) read-write, the
  Pod adds supplemental group 65532, and the permissions init container makes
  that directory group-writable (`2775`) for it. The exporter keeps its image's
  primary group. `cvd_user` keeps owning the directory, because `cvd load`
  rewrites host tools there on every boot. Flashed images are left writable
  for it too: `cvd load` pads vbmeta images in place;
- the Cuttlefish driver receives `images_dir` and `images_volume_limit` (from
  `storage.imageSize`), so a flash stops before the volume exceeds its size
  limit. Kubelet enforces that limit by evicting the Pod, not by failing a
  write. Templates cannot override either value;
- `env_config`'s `disk.default_build` is pinned to the image volume, and
  templates that load images from anywhere else (`boot.build`, `boot.kernel`,
  `boot.bootloader`, `boot.android_efi_loader`, `disk.super`) are rejected:
  the CVD would not boot what a lessee flashed.

Flashed images live only in the Pod's image volume. `ExitAndReplace` deletes
the Pod when the lease ends, so the next lessee starts from the pool's build
again; this is one reason `InPlaceReuse` is rejected. Leave room in
`storage.imageSize` for the largest partition a lessee will replace: the new
image is written next to the old one before it replaces it.

The health probe still fails a Pod whose own build does not boot. After a
flash, a boot failure is the lessee's images: the driver removes the failed
CVD and the probe keeps the Pod, so the lessee can flash again within the
lease.

## Runtime backends

`parameters.backend` selects how the exporter controls the runtime. `http`
(default) drives Host Orchestrator at `http://127.0.0.1:2081`. `exec` follows
the QEMU provisioner's launcher-socket pattern and Podcvd's control model: the
exporter runs `cvd` inside the runtime container through `jumpstarter-exec`, and
Host Orchestrator and the stock nginx service are not started.
`cuttlefish-host-resources` and the WebRTC operator (1080/1443) run next to the
launcher. With `webrtc_turn: true`, a private nginx instance listens on loopback
and proxies the operator on 1080 for display access through the lease. Both backends share image
preparation, scheduling, storage budgets, the NetworkPolicy and the health
state file.

In exec mode the provisioner adds a bounded `shared` emptyDir, a
`copy-jumpstarter-exec` init container that stages the binary from the exporter
image, a `JUMPSTARTER_LAUNCHER_SOCKET` variable on the exporter so lease teardown
calls `jumpstarter-exec shutdown`, and it injects `launcher_socket` and `cvd_user`
into the Cuttlefish driver. Template-provided `launcher_socket` values are
rejected unless `backend: exec` is set. The runtime container starts the two
services synchronously and then runs `jumpstarter-exec serve` as PID 1 from `/`,
so the container exits when the exporter shuts the launcher down. Serving from
`/` matters: every command inherits the launcher's working directory, and `cvd`
aborts when it cannot read that directory as `cvd_user`; the image's `/root`
WORKDIR is `0700`. The startup gate and the liveness probe run `cvd fleet`
through the launcher; a failing launcher is unhealthy even while the guest is
intentionally off. On a clean lease end the runtime container exits 0 within
seconds; kubelet may restart that native sidecar once before the ExporterSet
controller deletes the completed Pod, which is harmless.

`cvd_user` is accepted only with `backend: exec`; HTTP mode always uses
Host Orchestrator's `httpcvd` account.
`cvd` keeps its instance database per uid. `cvd_user` defaults to `httpcvd`,
the owner of the state directories. System services start as root, then
`jumpstarter-exec serve` drops to this non-root user; commands received over
`launcher.sock` run with that identity. The exporter writes `env_config` to
`/shared/env_config.json` for `cvd load`; `create_cvd` therefore still accepts
only the provisioner-approved `env_config`. Host Orchestrator operations
(`list_operations`) do not exist in exec mode because every `cvd` call is
synchronous. Inventory documents are normalized to the Host Orchestrator shape,
so clients see the same fields from both backends.

### A launcher beside Host Orchestrator

Some drivers must run a helper where the guest's Unix sockets are. The Wi-Fi
medium is one: wmediumd's API socket is
`/tmp/cf_env_<uid>/env-1/wmediumd_api_server` in the runtime container, and the
exporter container cannot open it. Set `parameters.runtime_launcher: true` to
keep the `http` backend and also get the launcher of exec mode: the `shared`
emptyDir, the `copy-jumpstarter-exec` init container, and
`JUMPSTARTER_LAUNCHER_SOCKET=/shared/launcher.sock` on the exporter. The runtime
container starts `jumpstarter-exec serve` in the background as `httpcvd`, the
user that owns the CVD, and then runs the image services as before. Host
Orchestrator stays in control of `cvd`: the Cuttlefish driver gets no
`launcher_socket`, and the startup gate and the liveness probe do not depend on
the launcher.

It is off by default because it widens what the exporter can do: commands
received over `launcher.sock` run in the privileged runtime container as
`httpcvd`, outside the checks that `create_cvd()` makes in managed mode. The
exec backend always runs the launcher; `runtime_launcher: false` is rejected
there.

| Parameter | Description | Default |
| --- | --- | --- |
| `runtime_launcher` | Run a `jumpstarter-exec` launcher in the runtime container of the `http` backend | `false` |

## WebRTC display over the lease

Set `parameters.webrtc_turn: true` to make the CVD's screen viewable by whoever
holds the lease. It is off by default: it adds a container, and exporters driven
over adb alone do not need it.

The isolation policy denies all ingress to the runtime Pod, and WebRTC media is
UDP addressed to the Pod's own interfaces - the streamer offers candidates like
`192.168.190.172:15550`. Opening ingress for those ports would defeat the policy
and still only serve viewers that can route to Pod IPs. A relay in the same Pod
solves the addressing instead, so the provisioner adds:

- **`cuttlefish-turn`**, a coturn sidecar listening on `127.0.0.1:3478/tcp`.
  Its UDP relay binds the Pod IP and accepts only the Pod IP or loopback as ICE
  peers. The browser allocates a relay over the forwarded TCP connection.
  The expected selected pair is the browser's Pod-IP relay candidate (for
  example `192.168.190.172:49160`) and the streamer's Pod-IP host candidate
  (for example `192.168.190.172:15550`). The streamer sends UDP to the relay
  in its own network namespace; coturn passes media back over the TCP forward.
- **a display nginx vhost**. In HTTP mode it is written to `sites-enabled`
  before the image's services start and proxies Host Orchestrator on 2081.
  In exec mode a private nginx instance uses `/tmp/jumpstarter-nginx.conf` and
  proxies the operator directly on 1080. Both override `/infra_config`, replacing
  the operator's public STUN server with the lease-forwarded TURN listener, and
  upgrade the signalling WebSocket.

The TURN TCP listener and display vhost are loopback-only; the UDP relay binds
the Pod IP for local streamer traffic. Both listeners join `health_ports` so a
dead relay or vhost fails the probe. On the client side this is
`j cuttlefish webrtc --forward`. In Chrome's `chrome://webrtc-internals`, inspect
the selected candidate pair to confirm `relay` (browser) to `host` (streamer).
The vhost rejects non-local Host headers, cross-site browser requests, and
Origins that differ from the forwarded UI URL. The local forward is still
accessible to native processes on the same computer.

| Parameter | Description | Default |
| --- | --- | --- |
| `webrtc_turn` | Enable the in-Pod TURN relay and display vhost | `false` |
| `turn_port` | coturn TCP listener, and the local port the client binds | `3478` |
| `webui_port` | nginx vhost serving the TURN-aware client page | `2090` |

Override the coturn image and pull policy with `spec.images.turn` on the
VirtualTargetClass or ExporterSet (ExporterSet takes precedence):

```yaml
images:
  turn:
    image: quay.io/coturn/coturn:4.7.0
    imagePullPolicy: IfNotPresent
```

The relay runs as a non-root user, without privilege escalation or Linux
capabilities, with CPU/memory requests of 10m/16Mi and limits of 500m/128Mi.
`turn_port` must be at least 1024. The fixed TURN credential is a protocol
requirement; access is controlled by the lease and the Pod's network isolation.

The client must bind the advertised `turn_port` locally. Only one display forward
using that port can run on a workstation at a time, including forwards from
other ExporterSets using the same port. To view two concurrently, configure a
different `turn_port` on each ExporterSet; changing `--ui-port` alone does not help.

Media crosses the lease over TCP (the relay-to-streamer leg is UDP on the
Pod's IP), so a lossy link degrades into stutter rather than WebRTC's
usual frame dropping.

## Failure and recovery behavior

The exporter liveness probe reads state written atomically by the managed driver.
It always checks runtime availability (Host Orchestrator or the launcher) and a
per-start runtime ID. Exec mode runs `/bin/true` through the launcher during an operation,
since `cvd fleet` can block behind `cvd load`; it reads the inventory once the
guest is expected to be running.
When the guest is expected to run, it also checks the CVD inventory/status and
simulator TCP listeners in the shared network namespace. It inspects
listeners instead of opening HCI connections that could disturb Bluetooth peers.
A listening socket alone does not prove simulator protocol correctness.

Intentional stop, destroy and reset leave the Pod healthy without a guest.
Create/start/restart/powerwash receive bounded transition time; failed or expired
operations fail health checks. A runtime sidecar restart invalidates the exporter
even if its HTTP API comes back: it must not silently resume a lease after losing
runtime state. Six failed checks, ten seconds apart, terminate the exporter.

With `ExitAndReplace`, the failed exporter remains associated with an active
lease. Release that lease to let the controller delete and replace the Pod;
reacquire a lease for a fresh device. Automatic replacement during an active
lease is not attempted. Use `ExitAndReplace` for managed Cuttlefish pools.

Validate recovery on disposable leased Pods by terminating the VMM, netsim, and
then the runtime sidecar in separate trials. A component may recover
within the probe failure window; verify guest and simulator functionality after
recovery. For unrecovered failures and runtime sidecar restarts, confirm liveness
failure, client disconnect, retention while leased, and replacement after release. Also
exercise intentional power off/on and destroy/create, which must remain healthy.
Actual CNI enforcement and colocated VSOCK/BT trials are required integration
checks beyond the local regression tests. OpenShift deployments additionally
require SCC admission and guest boot validation.
