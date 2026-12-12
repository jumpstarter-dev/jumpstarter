---
orphan: true
---

# JEP-0021: Dial-Out Host Agent for Off-Cluster Provisioners

| Field          | Value                                                                     |
| -------------- | ------------------------------------------------------------------------- |
| **JEP**        | 0021                                                                      |
| **Title**      | Dial-Out Host Agent for Off-Cluster Provisioners                          |
| **Author(s)**  | @kirkbrauer (Kirk Brauer)                                                 |
| **Status**     | Draft                                                                     |
| **Type**       | Standards Track                                                           |
| **Created**    | 2026-12-01                                                                |
| **Updated**    | 2026-12-01                                                                |
| **Discussion** | *TBD*                                                                     |
| **Requires**   | [JEP-0014](JEP-0014-virtual-scalable-exporters.md)                        |

---

## Abstract

The off-cluster `qemu-ssh.jumpstarter.dev` provisioner from JEP-0014 reaches
its lab hosts over SSH, so it cannot use a host that accepts no inbound
connections. This JEP adds a **host agent**, `jumpstarter-exec connect`. The
agent runs unprivileged on the host and dials *out* to the controller over the
same TLS ingress that exporters already use. The provisioner then reaches the
host through that connection instead of SSH. A new `HostAgent` resource gives
each host a revocable identity and a place to report capacity. A `Dial` RPC
lets the provisioner open a session to a connected agent. Each session runs
the existing `jumpstarter-exec` NDJSON protocol through the existing router.
Two native deployment flavours run one exporter per instance as a service of
the agent's account, with QEMU launched directly: **launchd** on macOS (a
LaunchAgent) and **systemd** on Linux (a user unit). This lets Apple Silicon
machines host many HVF-accelerated QEMU guests, and Linux hosts run
KVM-accelerated guests without root or containers. `transport: ssh` stays the default and does not
change.

## Motivation

JEP-0014 made `ExporterSet` able to scale virtual exporters onto machines
outside the cluster. The only implementation so far, `qemu-ssh`, uses SSH as
its control channel. On reconcile it connects to the host, writes podman
quadlets and an exporter config, and starts the units. It uses SSH again for
teardown. Leases never touch SSH, because the exporter itself dials out to the
controller.

That leaves two kinds of machines out:

1. **Hosts that accept no inbound connections.** Many lab networks forbid
   inbound connections to lab machines, SSH included. The machines may still
   open outbound connections, for example to the cluster ingress. SSH is the
   one thing `qemu-ssh` needs from them, and the one thing they can't give.
2. **macOS hosts.** An Apple Silicon machine with 64-192 GB of memory can run
   many QEMU guests with HVF acceleration. However, no container runtime on
   macOS gives QEMU access to HVF. The quadlet layout (a runtime container
   running `jumpstarter-exec serve`, an exporter container, and a shared
   volume) doesn't apply there. The exporter has to run natively and launch
   QEMU itself.

Using SSH as the control channel also costs something on the hosts where it
does work:

- The provisioner logs in as `root` by default and gets a full shell. Anyone
  who can read the credentials Secret, or who compromises the
  `exporter-set-controller`, has root on every lab host.
- Host keys are not verified yet (a `TODO(security)` in `ssh_host.go`).
- Each host must run sshd and accept connections from the cluster's egress
  addresses. This is one more firewall exception to justify, and on some
  networks it's the one that can't be granted.

### User Stories

- **As a** lab administrator whose network policy forbids inbound connections
  to lab machines, **I want to** add a machine to an `ExporterSet` by installing
  one outbound-only service on it, **so that** I can use its capacity without a
  firewall exception.
- **As a** CI owner with a rack of Apple Silicon machines, **I want** each
  machine to run as many QEMU guests as its memory allows, as ordinary
  lease-able exporters, **so that** tests run on HVF-accelerated aarch64 guests
  instead of slow emulation.
- **As a** security reviewer, **I want** the cluster's access to a lab host to
  be limited to an unprivileged account, a base directory and a list of
  commands that the host owner controls, and to be revocable from the cluster
  in one step, **so that** compromising the cluster does not give root on every
  lab machine.

### Non-Goals

- **Network isolation on macOS.** macOS offers an unprivileged account no
  network namespaces, so native instances share the host's stack and are kept
  apart by per-instance values, not by isolation.
- **Linking NICs of different instances** on purpose, for example two
  simulated boards on one segment. That needs a segment shared at
  `ExporterSet` or lease level, a separate design.
- **Detecting collisions with unrelated services** on the host. The host's
  port range must be kept free of them.
- **UDP `guestfwd`**, which slirp does not offer.

## Proposal

### Overview

```text
            lab host (no inbound)                      cluster
 ┌──────────────────────────────────────┐   ┌──────────────────────────────────────┐
 │ jumpstarter-exec connect  (agent)    │   │ jumpstarter-controller               │
 │   ├─ Listen  ───────────── TLS ──────┼──►│   HostAgentService.Listen / Report   │
 │   └─ per session ─┐                  │   │   HostAgentService.Dial  ◄───────┐   │
 │                   │                  │   │                                  │   │
 │ launchd / systemd │                  │   │ jumpstarter-router               │   │
 │   └─ jmp run …    └──── TLS ─────────┼──►│   RouterService.Stream ◄───┐     │   │
 │        └─ qemu                       │   │                            │     │   │
 │   └─ jmp run … (dials controller     │   │ exporter-set-controller    │     │   │
 │       like any exporter)             │   │   AgentHost (RemoteHost) ──┴─────┘   │
 └──────────────────────────────────────┘   └──────────────────────────────────────┘
```

All connections are opened **from** the host. The agent holds one long-lived
`Listen` stream to the controller and opens short-lived router streams on
demand, the same two endpoints an exporter on that host already dials.

### Registering a host

An administrator creates a `HostAgent` in the namespace where the
`ExporterSet`s live:

```yaml
apiVersion: jumpstarter.dev/v1alpha1
kind: HostAgent
metadata:
  name: mac-lab-07
  namespace: lab
  labels:
    os: macos
    arch: aarch64
spec:
  capacity:
    instances: 8        # hard limit on instances placed on this host
    memory: 96Gi        # optional: sum of instance memory requests
```

The controller mints two credentials for it, the same way it does for an
`Exporter`. The agent's own token goes in the Secret named in
`status.credential`. A **dial credential**, which the provisioner presents to
open sessions to this host and which is good for nothing else, goes in
`status.dialCredential`. The administrator copies the agent's token to the
host:

```console
$ kubectl -n lab get secret mac-lab-07-hostagent -o jsonpath='{.data.token}' \
    | base64 -d > host-agent.token
```

On the host, the agent runs as a service of an unprivileged account. On macOS
this is a LaunchDaemon with a `UserName` key, so it starts at boot without a
login session. On Linux it is a systemd user service of that account, with
lingering enabled (`loginctl enable-linger <user>`), so its user manager
starts at boot without a login session; the instances run under the same user
manager. The command line is the agent's whole configuration, and it lives on
the host:

```text
jumpstarter-exec connect \
  --endpoint grpc.jumpstarter.example.com:443 \
  --namespace lab --name mac-lab-07 \
  --token-file /Users/jumpstarter/.config/jumpstarter/host-agent.token \
  --ca-file    /Users/jumpstarter/.config/jumpstarter/ca.pem \
  --base-dir   /Users/jumpstarter/instances \
  --allow /bin/launchctl
```

For the launchd flavour that one command is the whole allowlist; for the
systemd flavour it is `--allow /usr/bin/systemctl`. The agent never runs `jmp`
or QEMU itself: the service manager starts `jmp`, and the QEMU driver starts
QEMU.

Once connected, the host shows up in the cluster:

```console
$ kubectl -n lab get hostagents
NAME         CONNECTED   INSTANCES   CPUS   MEMORY   VERSION   AGE
mac-lab-07   True        0/8         24     128Gi    0.9.0     3m
```

### Placing exporters on it

An `ExporterSet` selects the agent transport and a native flavour: launchd on
macOS, as here, or systemd on Linux:

```yaml
apiVersion: virtualtarget.jumpstarter.dev/v1alpha1
kind: ExporterSet
metadata:
  name: aarch64-mac-07
  namespace: lab
spec:
  virtualTargetClassName: qemu-aarch64-hvf
  minReplicas: 2
  maxReplicas: 8
  parameters:
    host:
      transport: agent       # default: ssh
      name: mac-lab-07       # a HostAgent in this namespace
    deployment: launchd      # default: quadlet
    launchd:
      jmp: /Users/jumpstarter/venv/bin/jmp
      path: /opt/homebrew/bin:/usr/bin:/bin
    resources:
      cpu: 4
      memory: 8Gi
  template:
    metadata:
      labels: {arch: aarch64, accel: hvf, virtual: "true"}
    spec:
      drivers:
        - name: qemu
          type: jumpstarter_driver_qemu.driver.Qemu
          config:
            arch: aarch64
```

The `ExporterSet` reconciler is unchanged. When it calls `Deploy`, the
provisioner:

1. checks that `mac-lab-07` is connected and has room (see
   [Capacity](#capacity-and-health));
2. records the host assignment on the `Exporter`, as it does today;
3. opens sessions to the agent to write
   `<base>/<exporter>/exporter.yaml` and a LaunchAgent plist, then runs
   `launchctl bootstrap user/<uid> <plist>`;
4. marks the `Exporter` deployed.

The instance's `jmp run` dials the controller like any other exporter. Users
lease it by label and never learn where it runs.

### `jumpstarter-exec connect`

`connect` is a third mode of the existing binary, beside `serve` (Unix socket)
and `exec`/`shutdown` (its clients). It runs one loop:

1. Read the token file. It is re-read on every reconnect, so a rotated token
   needs no restart.
2. Open a TLS channel to `--endpoint`, sending the standard exporter-style
   metadata (`authorization: Bearer …`, `jumpstarter-kind: HostAgent`,
   `jumpstarter-namespace`, `jumpstarter-name`).
3. Call `HostAgentService.Listen`, and every 30 s call `ReportStatus` with
   CPUs, memory, OS, architecture, uid, base directory, agent version and
   the instances found under the base directory. Instances are the
   non-hidden directories directly under the base directory.
4. For each `ListenResponse`, open `RouterService.Stream` to the given router
   endpoint with the given token and serve **one session** on it.
5. If anything fails, reconnect with jittered exponential backoff (1 s to 60 s).

A session is exactly what a `serve` connection is today: an NDJSON exchange
whose first message is the request. The agent serves it with the same handler
`serve` uses. It bridges the router stream to that handler through an
in-process socket pair, so exec semantics (stdin, signals, SIGTERM on
disconnect, exit codes) are those of the existing, tested code.

### The provisioner side: `AgentHost`

`AgentHost` implements the existing `RemoteHost` interface (`ssh_host.go`). Each
method is one session:

| `RemoteHost` method        | Session                                                          |
| -------------------------- | ---------------------------------------------------------------- |
| `RunCommand(ctx, cmd)`     | `Exec{argv: ["/bin/sh", "-c", cmd]}`                             |
| `Exec(ctx, argv)` *(new)*  | `Exec{argv}`                                                     |
| `ReconcileFile(ctx, p, c)` | `ReadFile{p}`, compare, `WriteFile{p, c, 0600}` if changed       |
| `RemoveFile(ctx, p)`       | `RemoveFile{p}`                                                  |
| `RemoveAll(ctx, p)` *(new)*| `RemoveAll{p}`                                                   |
| `MkdirAll(ctx, p)`         | `MkdirAll{p}`                                                    |
| `Close()`                  | closes the gRPC connections                                      |

`Exec` and `RemoveAll` are added to the interface. `SSHHost` gets
implementations of both: `Exec` shell-quotes argv and calls `RunCommand`, and
`RemoveAll` uses SFTP. The existing quadlet deployment code calls neither, so
what `transport: ssh` sends to a host does not change.

`RunCommand` is kept for the quadlet flavour, whose commands are shell
strings (`podman volume inspect … || podman volume create …`). The launchd
flavour uses only `Exec` and file operations, so it works under a strict
allowlist.

### API / Protocol Changes

All changes are additive.

#### New CRD: `HostAgent` (`jumpstarter.dev/v1alpha1`)

```go
type HostAgentSpec struct {
    // Username is an optional external (OIDC) identity allowed to act as this
    // agent, like Exporter.spec.username. Most agents use the minted token.
    Username *string `json:"username,omitempty"`

    // Capacity bounds what provisioners may place on this host.
    Capacity *HostAgentCapacity `json:"capacity,omitempty"`

    // Ports is the range per-instance ports come from: slot s owns
    // perInstance ports starting at base + s*perInstance (default 22200, 32).
    Ports *HostAgentPorts `json:"ports,omitempty"`

    // Multicast is the range per-instance groups come from
    // (default 239.255.0.0/16).
    Multicast *HostAgentMulticast `json:"multicast,omitempty"`
}

type HostAgentPorts struct {
    Base        *int32 `json:"base,omitempty"`
    PerInstance *int32 `json:"perInstance,omitempty"`
}

type HostAgentMulticast struct {
    Network string `json:"network,omitempty"` // an IPv4 multicast CIDR
}

type HostAgentCapacity struct {
    // Instances is the maximum number of instances on this host.
    Instances *int32 `json:"instances,omitempty"`
    // Memory bounds the sum of the memory requested by instances.
    Memory *resource.Quantity `json:"memory,omitempty"`
}

type HostAgentStatus struct {
    Credential     *corev1.LocalObjectReference `json:"credential,omitempty"`     // the agent's token
    DialCredential *corev1.LocalObjectReference `json:"dialCredential,omitempty"` // a provisioner's token
    Endpoint       string                       `json:"endpoint,omitempty"`
    Conditions     []metav1.Condition           `json:"conditions,omitempty"`     // Connected
    LastSeen       *metav1.Time                 `json:"lastSeen,omitempty"`
    TokenExpiresAt *metav1.Time                 `json:"tokenExpiresAt,omitempty"`

    // Reported by the agent.
    AgentVersion string             `json:"agentVersion,omitempty"`
    OS           string             `json:"os,omitempty"`
    Arch         string             `json:"arch,omitempty"`
    UID          *int64             `json:"uid,omitempty"`
    BaseDir      string             `json:"baseDir,omitempty"`
    CPUs         int32              `json:"cpus,omitempty"`
    Memory       *resource.Quantity `json:"memory,omitempty"`
    Instances    []string           `json:"instances,omitempty"`
}
```

The controller mints **two** credentials per `HostAgent` with its existing
signer, each stored in a Secret it owns:

| Secret                  | Subject                                  | Presented as (`jumpstarter-kind`) | Allows                               |
| ----------------------- | ---------------------------------------- | --------------------------------- | ------------------------------------ |
| `<name>-hostagent`      | `hostagent:<namespace>:<name>:<uid>`      | `HostAgent`                       | `Listen`, `ReportStatus`             |
| `<name>-hostagent-dial` | `hostagent-dial:<namespace>:<name>:<uid>` | `HostAgentDialer`                 | `Dial` to this one agent             |

Both subjects contain the object's UID, the same shape as
`Exporter.InternalSubject()`, so deleting the `HostAgent` revokes both at
once. Neither token can stand in for the other. `BasicAuthorizer` gains the
two cases, and both kinds go through the same authenticator and attributes
getter as exporters and clients (see DD-3).

#### New gRPC service: `jumpstarter.hostagent.v1.HostAgentService`

The service is served by `jumpstarter-controller` on its existing gRPC listener,
beside `ControllerService`. Putting it in its own package keeps it out of the
exporter and client namespace and lets the request names follow buf's
`STANDARD` lint.

```protobuf
syntax = "proto3";

package jumpstarter.hostagent.v1;

service HostAgentService {
  // Called by a host agent. Each response asks the agent to open one session
  // on the given router stream. Authenticated as kind HostAgent.
  rpc Listen(ListenRequest) returns (stream ListenResponse);

  // Called by a host agent about every 30 seconds.
  rpc ReportStatus(ReportStatusRequest) returns (ReportStatusResponse);

  // Called by a provisioner to open one session to a connected agent.
  // Authenticated with the agent's dial credential, as kind HostAgentDialer.
  rpc Dial(DialRequest) returns (DialResponse);
}

message ListenRequest {
  string agent_version = 1;
}

message ListenResponse {
  string router_endpoint = 1;
  string router_token = 2;
}

message ReportStatusRequest {
  string agent_version = 1;
  string os = 2;                      // "macos", "linux"
  string arch = 3;                    // "aarch64", "x86_64"
  int64 uid = 4;
  string base_dir = 5;
  uint32 cpus = 6;
  uint64 memory_bytes = 7;
  repeated string instances = 8;      // directory names under base_dir
}

message ReportStatusResponse {}

message DialRequest {
  string namespace = 1;
  string name = 2;
}

message DialResponse {
  string router_endpoint = 1;
  string router_token = 2;
}
```

`Dial` returns `UNAVAILABLE` at once if the named agent has no active `Listen`.
The router token is the controller's existing HS256 stream token with a
two-minute expiry. The router checks expiry only when the stream is opened, so
the short lifetime limits how long a leaked token is useful without limiting
how long a session can run.

#### Session protocol (NDJSON inside the router stream)

The payload of the router's `DATA` frames is the byte stream `serve` reads
from its Unix socket: newline-delimited JSON. The existing messages are
unchanged. The new messages are:

```text
client → agent                              agent → client
───────────────────────────────────────     ───────────────────────────────────
{"type":"ReadFile","path":P}                {"type":"FileData","data":B64}
                                            {"type":"Error","message":M,"kind":"not_found"}
{"type":"WriteFile","path":P,"data":B64,    {"type":"Done"}
  "mode":384}
{"type":"RemoveFile","path":P}              {"type":"Done"}        (absent is not an error)
{"type":"RemoveAll","path":P}               {"type":"Done"}
{"type":"MkdirAll","path":P}                {"type":"Done"}
```

`Error` gains an optional `kind` field (`not_found`, `denied`, `unsupported`).
The field is omitted when unset, so existing `Error` messages are byte-for-byte
unchanged. `WriteFile` creates missing parent directories, like `SSHHost`
does today.

The router relays a half-close without telling the peer, so a session always
ends in-band: an `Exec` with `Exit` or `Error`, and a file operation with
`FileData`, `Done` or `Error`. Both sides then close the stream.

`serve` rejects the new messages with `kind: "unsupported"`. On the Unix
socket nothing changes: the exporter in the sidecar can already run any
command in the runtime container, and file operations would add nothing.

#### Provisioner parameters

| Parameter            | Values                      | Default   | Meaning                                                        |
| -------------------- | --------------------------- | --------- | -------------------------------------------------------------- |
| `host.transport`     | `ssh`, `agent`              | `ssh`     | Control channel to the host                                    |
| `host.name`          | string                      | required  | DNS name or IP (`ssh`); `HostAgent` name (`agent`)             |
| `deployment`         | `quadlet`, `launchd`, `systemd` | `quadlet` | How instances run on the host                              |
| `launchd.jmp`        | absolute path               | required  | `jmp` of the prebuilt environment on the host                  |
| `launchd.path`       | `PATH` string               | see text  | `PATH` for the instance (QEMU lookup)                          |
| `launchd.domain`     | `user`, `gui`               | `user`    | launchd domain; `user` works without a login session           |
| `systemd.jmp`        | absolute path               | required  | As `launchd.jmp`                                               |
| `systemd.path`       | `PATH` string               | see text  | As `launchd.path`                                              |
| `allowFixedHostPorts` | bool                       | `false`   | Accept literal host ports on a shared network stack (one instance per host) |

`host.port` and `host.user` keep their meaning for `ssh` and are ignored for
`agent`. The native flavours (`launchd`, `systemd`) require `transport: agent`,
which supplies the host's OS, base directory and uid from its report. With `transport: ssh` it is
refused rather than silently deployed as quadlets. Supporting them over SSH
would also need slot accounting on the SSH path (see
[Future Possibilities](#future-possibilities)). `credentialsSecretRef` is required for `ssh`. It is not required for
`agent`, because the provisioner authenticates with the `HostAgent`'s dial
credential, found through `status.dialCredential`.

### Capacity and health

Before recording a host assignment, the provisioner reads the `HostAgent` and
refuses to place when:

- the agent's `Connected` condition is not `True`, or `lastSeen` is older than
  90 seconds;
- the number of `Exporter`s assigned to this host, **across all
  `ExporterSet`s** in the namespace, would exceed `spec.capacity.instances`;
- the sum of their requested memory (`parameters.resources.memory`, recorded
  per exporter in a `qemu-ssh.jumpstarter.dev/memory` annotation) would exceed
  `spec.capacity.memory`.

The refusal is an ordinary `Deploy` error, so the reconciler retries with
backoff and the exporter stays undeployed. There is no partial deploy to clean
up. The check and the assignment run under a per-host mutex in the provisioner
process, which with leader election is the only one placing exporters.

The provisioner gives each instance on a host a **slot**: the lowest index not
used by another exporter on that host, recorded in a
`qemu-ssh.jumpstarter.dev/slot` annotation. The slot selects the instance's
block of host resources (see
[Per-instance host resources](#per-instance-host-resources)). This is
JEP-0014's `slots` idea, assigned per host by the provisioner. Placement
refuses a slot whose block would fall outside the host's port or multicast
range.

`status.instances` lists the instance directories present on the host. Before
placing a native instance, the provisioner tears down every reported instance
that no `Exporter` on that host accounts for, an **orphan**: for example one
whose `Cleanup` gave up because the host was unreachable. Placement waits while
an orphan cannot be removed, so a slot and its ports are not handed out while
an old instance may still hold them. The report can lag by up to its interval,
so an instance that was just torn down may be torn down again, which is
harmless. An instance that is gone, for example after a host reboot, never
reconnects, and the `ExporterSet` reconciler already recycles exporters that
stay offline.

### Per-instance host resources

Native instances share the host's network stack, so anything host-wide must
differ per instance: TCP and UDP ports (guest forwards, socket backends, side
drivers such as simulators the guest reaches through `guestfwd`), multicast
groups, MACs on shared segments, and Unix socket paths. Templates mark every
such value with a placeholder, and the provisioner resolves it per instance
before writing `exporter.yaml`, across every driver's config, so a QEMU
backend and the driver that connects to it agree on one value:

| Placeholder | Resolves to |
| ----------- | ----------- |
| `${slot}` | The instance's slot (a number) |
| `${port:NAME}` | A port from the slot's block: `base + slot × perInstance + offset(NAME)` |
| `${port:NAME:N}` | The first of N consecutive ports, for programs that derive ports from a base |
| `${socket:NAME}` | A path in the instance's runtime directory |
| `${mcast:NAME}` | `ADDR:PORT`, a multicast group unique to the instance (also `${mcast_addr:NAME}`, `${mcast_port:NAME}`) |
| `${mac:NAME}` | A locally administered MAC unique on the host |

```yaml
drivers:
  - name: qemu
    type: jumpstarter_driver_qemu.driver.Qemu
    config:
      hostfwd:
        ssh:        {hostaddr: 127.0.0.1, hostport: "${port:ssh}", guestport: 22}
        automation: {hostaddr: 127.0.0.1, hostport: "${port:automation}", guestport: 8080}
      serial_ports:
        gnss: {listen: "127.0.0.1:${port:gnss}"}
      backends:
        - {kind: netdev, type: socket, id: lan, mcast: "${mcast:lan}"}
      devices:
        - {driver: virtio-net-pci, netdev: lan, mac: "${mac:lan}"}
      extra_args: ["-netdev", "user,id=sims,guestfwd=tcp:10.0.2.100:5000-tcp:127.0.0.1:${port:sim}"]
  - name: sim
    type: jumpstarter_driver_network.driver.TcpNetwork
    config: {host: 127.0.0.1, port: "${port:sim}"}
```

Rules:

- A value that is exactly one numeric placeholder (`slot`, `port`,
  `mcast_port`) becomes a number; anything else is substituted as text. Other
  `${…}` text, and templates without placeholders, are unchanged.
- Names map to offsets deterministically (`ssh` first, then by name), so an
  instance gets the same values on every deploy. The template's total must
  fit in `perInstance`.
- The ranges belong to the `HostAgent`, not the `ExporterSet`, so every
  `ExporterSet` on a host draws from one allocation.
- **Multicast is pinned to the loopback interface**: the provisioner sets
  `localaddr=127.0.0.1` on socket backends with `mcast`, and `local.host` on
  `dgram` backends whose remote host is a placeholder, and refuses any other
  value. Without it a segment follows the default route; on macOS
  `239.0.0.0/8` routes out the physical interface, so segments on different
  hosts of a LAN would merge.
- On the native flavours, literal host ports and groups are refused where they
  can be recognised: `hostfwd` host ports and a backend's `listen`, `mcast`,
  `addr.port` and `local.port`. Free-form argument strings cannot be checked.
  `parameters.allowFixedHostPorts: true` accepts literal values on a host that
  runs one instance at a time.
- The quadlet flavours resolve placeholders as for slot 0, with sockets in the
  shared volume: each instance has its own network namespace, unless
  `runtime.host_network` is set, in which case placeholders do not keep them
  apart.
- **A guest that reaches per-instance host services needs a `guestfwd` address
  other than the gateway.** slirp maps `10.0.2.2:P` to the host-wide
  `127.0.0.1:P`, and refuses a `guestfwd` rule on `10.0.2.2` ("Conflicting/invalid
  host:port in guest forwarding rule", checked on QEMU 10.1), while an address
  such as `10.0.2.100` works. `guestfwd` is TCP only.

### Native flavours: launchd and systemd

The two native flavours share everything but the service manager. Each
instance gets one directory under the agent's base directory, the exporter
runs `jmp run` from a prebuilt environment on the host, and the QEMU driver
launches QEMU itself. There is no runtime container and no `launcher_socket`,
so QEMU uses the host's accelerator directly. The flavour must match the OS the
agent reports (`macos` for launchd, `linux` for systemd), and each drives its
service manager with one absolute command, so the agent's allowlist can be
exactly that command.

Driver enrichment for both omits `launcher_socket`, sets the default guest
SSH forward to `127.0.0.1:${port:ssh}`, points the default `tcp` driver at the
same port, and does not default `default_partitions` to Linux firmware paths
(they differ between hosts; the template sets them). Enrichment applies only
to the upstream `Qemu` driver type; a subclass's template sets these itself.

Each instance's `TMPDIR`, where the QEMU driver keeps its disks and sockets,
is a short **runtime directory**, `<base>/.s/<first 8 hex digits of the name's
SHA-256>`. It is short so socket paths stay within the Unix limit (103 bytes on
macOS): placement refuses a base directory too long for the QEMU driver's own
sockets. It is hidden so the agent does not report it as an instance, and it
derives from the name alone, so an orphan's can be found without asking the
host.

The instance directory and service are recorded on the `Exporter` before the
host is touched (`qemu-ssh.jumpstarter.dev/instance-dir` and `…/service`), and
teardown acts on them only if they name that exporter. Every step is
idempotent, so a retried `Deploy` converges.

#### launchd (macOS)

Each instance gets one directory and one job:

```text
<base>/<exporter>/
  exporter.yaml                       0600  ExporterConfig (token inside)
  dev.jumpstarter.<exporter>.plist    0600  LaunchAgent
  exporter.log                              stdout + stderr
```

```xml
<dict>
  <key>Label</key>                  <string>dev.jumpstarter.EXPORTER</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/jumpstarter/venv/bin/jmp</string>
    <string>run</string>
    <string>--exporter-config</string>
    <string>BASE/EXPORTER/exporter.yaml</string>
  </array>
  <key>WorkingDirectory</key>       <string>BASE/EXPORTER</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>                 <string>/opt/homebrew/bin:/usr/bin:/bin</string>
    <key>TMPDIR</key>               <string>BASE/.s/HASH</string>
  </dict>
  <key>RunAtLoad</key>              <true/>
  <key>KeepAlive</key>              <dict><key>SuccessfulExit</key><false/></dict>
  <key>LimitLoadToSessionType</key> <string>Background</string>
  <key>ProcessType</key>            <string>Standard</string>
  <key>ExitTimeOut</key>            <integer>60</integer>
  <key>StandardOutPath</key>        <string>BASE/EXPORTER/exporter.log</string>
  <key>StandardErrorPath</key>      <string>BASE/EXPORTER/exporter.log</string>
</dict>
```

It mirrors the quadlet exporter unit:

- `KeepAlive.SuccessfulExit = false` is `Restart=on-failure`. An exporter that
  exits 0 on lease end (`exitOnLeaseEnd`) stays down and is replaced by the
  reconciler.
- `ExitTimeOut` is `TimeoutStopSec`.
- `LimitLoadToSessionType = Background` is what lets an unprivileged account
  bootstrap the job into `user/<uid>` with no GUI login. This was checked on
  macOS: without it, `launchctl bootstrap user/<uid>` fails with error 5.

Deploy is, in order:

1. `MkdirAll <inst>/tmp`;
2. `ReconcileFile exporter.yaml`;
3. `ReconcileFile <plist>`;
4. `Exec /bin/launchctl bootout <domain>/<label>`, with its exit status
   ignored;
5. `Exec /bin/launchctl bootstrap <domain> <plist>`, which must exit 0.

Teardown is `launchctl bootout`, then `RemoveAll <inst>`.

#### systemd (Linux)

The layout is the same, with `jumpstarter-<exporter>.service` in place of the
plist:

```ini
[Unit]
Description=Jumpstarter exporter EXPORTER

[Service]
Type=exec
ExecStart=/home/jumpstarter/venv/bin/jmp run --exporter-config BASE/EXPORTER/exporter.yaml
WorkingDirectory=BASE/EXPORTER
Environment=PATH=/usr/local/bin:/usr/bin:/bin
Environment=TMPDIR=BASE/.s/HASH
Restart=on-failure
TimeoutStopSec=60
StandardOutput=append:BASE/EXPORTER/exporter.log
StandardError=append:BASE/EXPORTER/exporter.log
```

It mirrors the quadlet exporter unit (`Restart=on-failure`, `TimeoutStopSec`).
It has no `[Install]` section: like the quadlet units it is started, not
enabled, and after a reboot the reconciler replaces it. The unit file stays in
the instance directory and is *linked* into the user manager, so the agent
never writes outside its base directory. Values systemd would interpret in a
unit file (whitespace, quotes, backslashes, `%`, `;`) are refused rather than
escaped.

Deploy writes the directory, config and unit as for launchd, then runs:

1. `Exec /usr/bin/systemctl --user link --force <unit file>`;
2. `Exec /usr/bin/systemctl --user daemon-reload`;
3. `Exec /usr/bin/systemctl --user restart <unit>`.

Each must exit 0. Teardown is `systemctl --user stop` and `disable` (which
removes the link), `RemoveAll <inst>`, then `daemon-reload`.

The account needs a user manager that runs without a login session
(`loginctl enable-linger <user>`) and access to `/dev/kvm` (usually the `kvm`
group).

### Hardware Considerations

- **Apple Silicon and HVF.** QEMU needs the `com.apple.security.hypervisor`
  entitlement, which the Homebrew build has. HVF accelerates guests of the
  host's architecture (aarch64). Other architectures fall back to TCG.
- **Graphics.** `egl-headless` is not available on macOS, so a headless guest
  renders in software. This costs host CPU per instance, and
  `spec.capacity.instances` should account for it, not only memory.
- **Memory.** Guest memory is wired by HVF while the guest runs. Leave room
  for the host. A practical `capacity.memory` is the physical memory minus
  8-16 GiB.
- **Sleep and power.** A lab Mac must not sleep (`pmset -a sleep 0`). Sleep
  drops the agent's connection and every exporter's, and the reconciler
  recycles them.
- **Reboots.** Instance jobs live in `user/<uid>` and do not survive a reboot.
  The agent does, as a LaunchDaemon. Its instance list then comes back empty,
  the stale exporters go offline and are recycled, and replacements are
  deployed onto the same host.
- **Linux and KVM.** With the systemd flavour, QEMU runs as the agent's
  account, which needs read-write access to `/dev/kvm`. The agent can also
  drive the existing quadlet flavour, but that flavour writes to
  `/etc/containers/systemd`, runs `systemctl` as root and uses shell strings.
  It therefore needs a root agent with no allowlist and gives up most of the
  confinement below. Prefer the systemd flavour; a rootless quadlet flavour is
  a possible follow-up for hosts that want containers (see
  [Future Possibilities](#future-possibilities)).

## Design Decisions

### DD-1: gRPC to the controller, not WebSocket

**Alternatives considered:**

1. **gRPC streams on the controller's existing listener.**
2. **A WebSocket endpoint** (`wss://…/hostagent`) carrying a custom framing.

**Decision:** gRPC.

**Rationale:** The ingress and route that the operator creates for the
controller use TLS **passthrough** (`nginx.ingress.kubernetes.io/ssl-passthrough`
and `TLSTerminationPassthrough`). The controller terminates TLS itself and
speaks only gRPC, so the ingress can't route by path. A WebSocket endpoint
would need either a second ingress host and certificate, or protocol sniffing
on the controller's listener. gRPC needs neither: the agent reaches the
controller exactly as an exporter does. It also gets the existing bearer-token
interceptors and auth-failure logging, generated stubs on the Go side, and
HTTP/2 keepalives that hold a long-idle stream open through load balancers.

The cost is on the Rust side. `jumpstarter-exec` today depends only on
`serde`, `serde_json` and `base64`, has no async runtime, and is about 0.6 MB.
A gRPC client needs `tokio`, `hyper`/`h2`, `tonic`, `prost` and `rustls`. In
the reference implementation the release binary grows from 0.6 MB to 2.9 MB
(aarch64, stripped, LTO), and the dependency tree from 15 to 112 crates. A WebSocket client
(`tungstenite` plus `rustls`) would be smaller, but not by enough to justify a
second ingress. DD-5 keeps that cost out of the sidecar image.

### DD-2: Signalling on the controller, sessions on the router

**Alternatives considered:**

1. **One bidi stream per agent, multiplexed by the controller.** Each command
   becomes a sub-stream with an id, and the controller relays frames between
   the provisioner and the agent.
2. **Reuse `Listen` and the router.** The agent's long-lived stream carries
   only "open a session at this router stream", and each session is its own
   router stream.

**Decision:** Reuse `Listen` and the router.

**Rationale:** Option 1 needs a framing layer, per-sub-stream flow control and
buffering in the controller. Without them, one large `WriteFile` or chatty
command holds up every other command to that host, and the controller's memory
grows with in-flight data. HTTP/2 already provides this, per stream, and the
router already pairs two authenticated streams and relays them. That is how
every client-to-exporter connection works today, and the router scales
horizontally for it. With option 2 the controller handles only small
signalling messages and never touches session data. The NDJSON protocol runs
unchanged inside each stream, so the agent reuses the `serve` handler as it
is.

The price is a `Dial` call and two router connections per operation. That
adds tens of milliseconds to steps that take seconds (`launchctl bootstrap`,
image pulls). A deploy is about ten operations. The agent also connects to the
router, not only the controller, but those are the same two endpoints its own
exporters already reach. The firewall rule for a host is therefore "outbound
to the controller and router endpoints", which the exporters on it need
anyway.

### DD-3: How the provisioner authenticates to `Dial`

**Alternatives considered:**

1. **A per-host dial credential.** The controller mints a second token for
   each `HostAgent` and stores it in a Secret. The provisioner reads the
   Secret and presents the token to `Dial`.
2. **The provisioner's ServiceAccount**, using a projected token with the
   audience `https://jumpstarter.dev/controller`. The controller verifies it
   with a `TokenReview` and authorizes it with a `SubjectAccessReview` for
   `create` on a `hostagents/exec` subresource.
3. **Run the agent endpoint inside `exporter-set-controller`**, so that no
   provisioner-to-controller hop is needed.
4. **Share the router key with the provisioner**, so that it mints its own
   stream tokens.

**Decision:** Option 1.

**Rationale:** The `exporter-set-controller` is a separate Deployment from the
controller, so a hop is unavoidable. Option 1 matches the trust model the
off-cluster provisioner already has. The provisioner can read every Secret in
its namespace, because that is where it finds the SSH key for
`transport: ssh` and each exporter's token. A dial credential in a Secret is
therefore no wider than what it holds today, and it is narrower than an SSH
key: one token reaches one host, as an unprivileged account. The credential is
minted, stored, rotated and revoked exactly like an exporter's, through the
existing signer, authenticator and `BasicAuthorizer`. That needs no new
cluster-scoped privileges for the operator or the controller.

Option 2 is the stronger long-term design. Access would be a reviewable RBAC
rule, like `pods/exec`, held by a ServiceAccount with rotating, audience-bound
tokens. It needs `create` on `tokenreviews` and `subjectaccessreviews`, which
are cluster-scoped. Today the operator gives the controller only a namespaced
Role, so the operator would have to start binding `system:auth-delegator`,
and its own privileges would grow to match. That is a change to the project's
security posture that deserves its own proposal. The workload identity work in
JEP-0018 is the natural place for it, and it could replace the dial
credential without changing the agent or the session protocol.

Option 3 needs a second externally reachable endpoint per provisioner, which
is the problem DD-1 avoids. Option 4 spreads a signing key that lets its
holder pair with any exporter stream, and still needs the controller to
signal the agent.

### DD-4: A `HostAgent` resource for host identity

**Alternatives considered:**

1. **A new `HostAgent` CRD** in `jumpstarter.dev`, with its credential minted
   by the controller like an `Exporter`'s.
2. **Hosts as entries in `VirtualTargetClass`/`ExporterSet` parameters**, with
   a token per entry in a Secret.
3. **Match hosts by DNS name**, as `transport: ssh` does.

**Decision:** Option 1.

**Rationale:** A host has a lifetime independent of any one `ExporterSet`.
Several sets may share it, and capacity must be counted across all of them, so
it needs to be an object. The controller already mints, stores, rotates and
authorizes credentials for `Exporter` and `Client`, and `HostAgent` reuses all
of that unchanged. Deleting the object revokes the agent at once, because the
object's UID is part of the token subject. The object also gives the agent a
place to report status that `kubectl` and the provisioner both read.

Option 3 is unsafe for this transport. A host with no inbound connections has
no address the cluster can check, so identity has to be the credential the
host presents.

`HostAgent` lives in `jumpstarter.dev`, not `virtualtarget.jumpstarter.dev`,
because the controller owns its credential and authentication. Nothing in it
is specific to virtual targets.

### DD-5: `connect` behind a Cargo feature

**Alternatives considered:**

1. **A `connect` Cargo feature of `jumpstarter-exec`**, off by default.
2. **Always built in.**
3. **A separate crate and binary** (`jumpstarter-host-agent`).

**Decision:** Option 1.

**Rationale:** The default build is what the exporter image stages into every
runtime container as PID 1, and it stays dependency-light and small. Host
builds use `--features connect`. Keeping one binary means `connect` serves
sessions with the same handler, protocol types and tests as `serve`, instead
of copying them into a second crate. CI builds, tests and lints both feature
sets.

### DD-6: Host-local policy, generic operations

**Alternatives considered:**

1. **Generic operations (exec and files), with the policy configured on the
   host.** The policy covers the base directory, the command allowlist and
   environment filtering.
2. **The same, with the policy pushed from the cluster** (for example on the
   `HostAgent` spec).
3. **A typed instance API**: the agent knows how to create, list and delete
   instances, and the cluster sends only exporter configs.

**Decision:** Option 1.

**Rationale:** The policy limits what the *cluster* can make the host do. If
the cluster could change it (option 2), a compromised controller could widen
it, so it is set only where the host owner controls it: the agent's command
line.

Option 3 is the tightest, because the cluster could no longer choose what runs
at all. However, it moves deployment logic (plist and quadlet rendering,
driver enrichment, slots) into an agent installed on many machines that the
cluster can't reach to upgrade. With option 1 the agent stays simple and
rarely changes, and every deployment change ships with the controller. Option
3 remains possible later as an extra, stricter mode (see
[Future Possibilities](#future-possibilities)).

### DD-7: Per-instance host resources by template placeholders

**Alternatives considered:**

1. **Placeholders in the template**, resolved by the provisioner from ranges on
   the `HostAgent`.
2. **Per-driver settings**: the provisioner knows which fields of which drivers
   bind host resources, and rewrites them.
3. **An allocator in the agent**, which hands out ports when an instance starts.

**Decision:** Option 1.

**Rationale:** QEMU backends and devices take free-form options, programs
derive ports from a base, and side drivers of any type bind ports of their
own. Option 2 would have to understand every one of them and still miss
argument strings. Placeholders let the template say what is per-instance,
work for any driver, and keep related values consistent because one name
resolves to one value everywhere. Option 3 contradicts DD-6 (keep the agent
simple and rarely upgraded) and needs state and a round trip, while the cluster
already holds every slot on the host. Ranges live on the `HostAgent`, not the
`ExporterSet`, because the host is what they must not overlap on.

## Design Details

### Security model

What the cluster can do to a host, compared with `transport: ssh`:

| Property                  | `transport: ssh`                         | `transport: agent`                                               |
| ------------------------- | ---------------------------------------- | ---------------------------------------------------------------- |
| Listening port on host    | sshd                                     | **none**                                                         |
| Firewall rule             | inbound from cluster egress              | outbound to controller and router endpoints                      |
| Account                   | `root` by default                        | the agent's unprivileged account                                 |
| Credential                | SSH private key in a Secret, all hosts   | one token per host; revoke by deleting the `HostAgent`           |
| Server identity check     | not yet (host keys ignored)              | TLS: agent verifies controller and router against its CA         |
| Commands                  | full shell                               | optional exact-path allowlist, no shell unless `/bin/sh` is allowed |
| File access               | anything `root` can write over SFTP      | file operations confined to `--base-dir`                         |
| Who sets the limits       | n/a                                      | the host owner, on the host                                      |
| Who may open a session    | anyone who can read the key Secret       | anyone who can read the host's dial-credential Secret            |
| Reach of one credential   | every host that trusts the key           | one host                                                         |

The agent's local policy:

- **Base directory.** File operations accept only absolute paths without `..`
  components. The deepest existing ancestor of the path must canonicalize to a
  location inside the canonicalized base directory, and a final component that
  is a symlink is refused. `Exec`'s `cwd` defaults to the base directory and
  must lie inside it. Instance directories are what `ReportStatus` lists.
- **Allowlist** (`--allow PATH`, repeatable). When given, `argv[0]` must equal
  an allowed path exactly. There is no `PATH` lookup and no basename matching.
  `RunCommand`'s `/bin/sh -c` is therefore refused unless `/bin/sh` is
  allowed, which is why the native flavours use only `Exec`.
- **Environment.** In connect mode, variables beginning with `DYLD_` or `LD_`
  are refused. They would let a caller inject code into an allowed binary.
- **`Shutdown`** is refused in connect mode. The cluster can't stop the agent.

**What the allowlist does not do.** Any allowlist that can start a service
(`launchctl`, `systemctl --user`) can start an arbitrary program as the
agent's account, because the caller writes the plist or unit. The allowlist
narrows what an accidental or confused caller can do, and it keeps a shell out
of reach. The **security boundary** is the account. Run the agent as a
dedicated user with no administrator rights, no `sudo`, and no access to
anything on the host that should be safe from the cluster. That is still a
large reduction from `root` over SSH. Making the allowlist a true boundary
needs the typed instance API (DD-6, option 3).

### Connection lifecycle

```text
agent                         controller                          provisioner
  │ Listen(agent_version) ───────►│ queue[ns/name] = stream            │
  │                               │ Connected=True, lastSeen           │
  │ ReportStatus (every 30s) ────►│ status ← resources, instances      │
  │                               │◄──── Dial(ns, name) [dial token] ──│
  │                               │ authorize as HostAgentDialer       │
  │◄──── ListenResponse(ep, tok) ─│──────── DialResponse(ep, tok) ────►│
  │ Router.Stream(tok) ─────────────────── router ◄──── Router.Stream(tok)
  │◄═════════════════ NDJSON session (Exec / ReadFile / …) ═══════════►│
  │ close                                                     close    │
```

- **Controller restarts.** `Listen` breaks, the agent reconnects with backoff,
  and the controller sets `Connected=False` when the stream ends. A `Dial` in
  the gap fails with `UNAVAILABLE`, and the reconcile retries.
- **Agent restarts.** In-flight sessions end, and their children get SIGTERM,
  exactly as a `serve` client disconnect does today. Launched instances are
  launchd jobs, not agent children, so they are unaffected.
- **A second agent with the same identity.** The newer `Listen` replaces the
  older one, as with exporters. A log line records the replacement.
- **The agent never joins the router stream.** The provisioner's operation is
  bounded by its context deadline (default 2 minutes per command, as with
  SSH), and the router drops the unpaired half.
- **Keepalive.** The agent sends HTTP/2 pings every 30 s, so an idle `Listen`
  survives proxy idle timeouts.

### Concurrency

The controller keeps a map from `HostAgent` to its listen queue, the same
structure it uses for exporters. It is in memory, which matches the
single-replica controller. The agent serves sessions concurrently, one thread
pair per session as `serve` does, and shares one child registry across them.
`AgentHost` is safe for concurrent use. Unlike `SSHHost`, it needs no mutex,
because each operation has its own stream.

### Operator changes

- Install the `HostAgent` CRD.
- Grant the controller's Role `hostagents`, `hostagents/status` and
  `hostagents/finalizers`, as for the other `jumpstarter.dev` kinds.
- Grant each `exporter-set-controller` `get`/`list`/`watch` on `hostagents`.
  It can already read Secrets in its namespace.

Nothing cluster-scoped changes.

## Test Plan

### Unit Tests

- **Rust:**
  - protocol round-trips for the new messages, and an unchanged `Error`
    encoding when `kind` is unset;
  - policy: path confinement (`..`, symlinked ancestors, a symlink as the
    final component, relative paths), allowlist matching, `DYLD_`/`LD_`
    refusal, `Shutdown` refused;
  - `serve` rejecting file operations.
- **Go:**
  - `ParseHost` with `transport`, defaults and errors;
  - the capacity check (instances, memory, stale or disconnected agents) and
    slot allocation;
  - placeholder layout, resolution and errors; two instances on one host
    getting disjoint values; multicast pinning; refusal of fixed host ports;
    orphan removal before placement;
  - launchd plist and systemd unit rendering, with golden files and the same
    injection checks
    that `validateQuadletValue` applies;
  - `BasicAuthorizer` for `HostAgent`;
  - `HostAgent` credential reconciliation.

### Integration Tests

- **Rust (`tests/connect.rs`):**
  - in-process fake `HostAgentService` and `RouterService` servers built with
    `tonic`, running the real `connect` binary against them;
  - `Exec` with stdout, stderr, exit codes and stdin, plus the file
    operations, run through the fake router;
  - allowlist and base-directory denials;
  - reconnect after the fake controller restarts;
  - token re-read on reconnect.
- **Go (`agent_host_test.go`, mirroring `ssh_host_test.go`):**
  - `AgentHost` against the real `RouterService` and a fake agent;
  - every `RemoteHost` method, timeouts, an unavailable agent, and a large
    file.
- **Go (`qemu_ssh_test.go`):**
  - `Deploy` and `Cleanup` with `transport: agent` through a recording fake
    `RemoteHost`;
  - the existing `transport: ssh` tests unchanged, plus a golden check that
    the SSH command and file sequence is byte-for-byte identical.
- **Controller (`envtest`):**
  - `Listen`, `ReportStatus` and `Dial` through the real authorizer;
  - agent and dial credentials refused in each other's place, and both
    refused after the `HostAgent` is recreated;
  - `Connected` condition transitions;
  - `UNAVAILABLE` without a listener.

### Hardware-in-the-Loop Tests

None in CI. Hosted macOS runners are themselves virtual machines, so HVF for
guests and headless `user/<uid>` launchd jobs can't be relied on there. The
launchd flavour is covered by golden-file tests in CI and by the manual
verification below.

### Manual Verification

On an Apple Silicon Mac, with the agent running as a LaunchDaemon under an
unprivileged account and no inbound connections allowed:

1. Scale an `ExporterSet` with `transport: agent, deployment: launchd` to
   several replicas.
2. Lease each exporter, boot an aarch64 guest with HVF, and SSH into it
   through the exporter.
3. Reboot the host, and confirm that the agent reconnects and the exporters
   are recycled.
4. Delete the `HostAgent`, and confirm that the agent is refused within one
   reconnect.

Then the same on a Linux host with `deployment: systemd`, the agent as a
lingering systemd user service with `--allow /usr/bin/systemctl`, and KVM
guests.

Opt-in tests cover the service-manager half of this without guests:
`JUMPSTARTER_LAUNCHD_E2E=1` and `JUMPSTARTER_SYSTEMD_E2E=1` deploy a real
LaunchAgent or user unit through the real agent and router, run a stand-in
`jmp`, redeploy and tear down.

## Acceptance Criteria

- [ ] `jumpstarter-exec connect` serves `Exec` and the file operations through
      the router, with integration tests. `cargo clippy -D warnings` is clean
      with and without `--features connect`.
- [ ] The default `jumpstarter-exec` build gains no dependencies.
- [ ] `HostAgent` CRD, credential minting, `HostAgentService` and RBAC are
      merged with tests.
- [ ] `AgentHost` implements `RemoteHost`, and `transport: agent` deploys and
      tears down instances in tests.
- [ ] Existing `transport: ssh` tests pass unchanged, and a golden test pins
      the SSH command sequence.
- [ ] The provisioner refuses to place past `capacity.instances` and
      `capacity.memory`, or on a disconnected agent.
- [ ] Two instances of a multi-NIC template run on one host with no shared
      port, group, MAC or socket, and an orphaned instance is removed before
      its slot is reused.
- [ ] The launchd flavour deploys and tears down a working HVF guest on a Mac
      (manual verification above).
- [ ] The systemd flavour deploys and tears down a working KVM guest on a
      Linux host, with the agent as a lingering user service (manual
      verification above).
- [ ] User documentation covers agent installation (macOS LaunchDaemon, Linux
      systemd), `HostAgent` registration and the security model.

## Graduation Criteria

### Experimental

`transport: agent` and `deployment: launchd` ship marked experimental in the
provisioner documentation. Feedback wanted:

- reconnect behaviour behind real proxies;
- whether `capacity` is enough to size macOS hosts;
- what an allowlist looks like in practice.

### Stable

- At least one release in which a multi-host macOS pool ran CI workloads.
- At least one release in which the systemd flavour ran CI workloads on
  Linux hosts.
- No open security findings against the agent.

## Backward Compatibility

- All protocol changes are additive. A new gRPC package, new NDJSON message
  types, and an optional field on `Error` that is omitted when empty.
  Existing peers never send or receive the new messages.
- `HostAgent` is a new CRD, and the operator installs it on upgrade.
- `transport` defaults to `ssh` and `deployment` to `quadlet`. Existing
  `ExporterSet`s render and behave identically, and the new annotations
  (`memory`, `slot`, `transport`, and for the native flavours `deployment`,
  `instance-dir` and `service`) are written only for `transport: agent`.
- `RemoteHost` gains two methods. It is an internal Go interface, so no
  external implementations exist.
- An older controller has no `HostAgentService`. The agent logs
  `UNIMPLEMENTED` and keeps retrying.

## Consequences

### Positive

- Hosts that accept no inbound connections can join an `ExporterSet`.
- Apple Silicon machines become dense, HVF-accelerated exporter hosts.
- The cluster's reach into a host shrinks from root over SSH to an account,
  a base directory and a command list, all chosen by the host owner. It can
  be revoked in one `kubectl delete`.
- Host capacity becomes visible (`kubectl get hostagents`) and enforced across
  `ExporterSet`s.
- No new data path. Sessions use the router and the protocol that already
  exist.

### Negative

- `tonic` and `tokio` enter the Rust workspace, behind a feature.
- The controller gains a service and a CRD.
- A dial credential is a long-lived bearer token in a Secret, like an
  exporter token. DD-3 explains why this is acceptable for now and what
  should replace it.
- The provisioner is still named `qemu-ssh` while serving a transport that
  isn't SSH.
- One more long-lived stream per host on the single-replica controller. This
  is the same cost as one more exporter.

### Risks

- **An allowlist that is mistaken for a sandbox.** Mitigated by stating
  plainly what it does not do (above) and by recommending a dedicated
  account.
- **launchd behaviour across macOS versions** (`user/<uid>` domain rules,
  background job throttling). It is covered by manual verification each
  release while the feature is experimental.
- **Secret read access is broader than intended.** Anyone who can read
  Secrets in the namespace can open sessions to its hosts. This is the same
  exposure as the SSH key Secret today, and it is a reason to keep
  `ExporterSet` namespaces tightly scoped.

## Rejected Alternatives

- **A reverse SSH tunnel from the host.** It keeps the full-shell, root-key
  model and needs an SSH endpoint in the cluster: a second ingress, and an
  sshd to secure.
- **A general device-management agent** (for example, Flight Control, as
  JEP-0017 proposes for lab-config hosts). It fits long-lived, OS-image-managed
  Linux hosts, where it applies declarative specs on its own schedule. Here the
  provisioner needs synchronous, per-instance operations driven by the
  `ExporterSet` reconciler, and the agent has to run on macOS. The two can
  coexist: a host managed by such an agent can also run this one.
- **Run exporters only, with no provisioner on these hosts.** A static
  exporter config per host works today, but loses the scaling, recycling and
  capacity accounting that are the point of `ExporterSet`.

## Prior Art

- **Kubernetes `pods/exec`**: an RBAC subresource authorizing "run a command
  over a stream". It is the model for the ServiceAccount-based alternative in
  DD-3.
- **The Jumpstarter exporter**: dial out, `Listen` for router tokens, pair on
  the router. The agent is that pattern applied to host management.
- **Outbound-only CI runners** (for example, self-hosted GitHub Actions and
  GitLab runners): a long-lived authenticated poll or stream, revocable
  registration, and labels for placement.
- **Konnectivity and the Kubernetes API server network proxy**: an agent that
  dials out so the control plane can reach an otherwise unreachable network.

## Unresolved Questions

- **Provisioner naming.** Keep `qemu-ssh.jumpstarter.dev` for every transport,
  or add an alias such as `qemu-host.jumpstarter.dev`? This JEP keeps the name
  and defers the alias.
- **Linux agent packaging.** Ship the `connect` build as a release artifact,
  in an RPM, or both? This can be decided during implementation.
- **CPU capacity.** Only instance count and memory are enforced. Should
  `capacity.cpu` be added, given that macOS guests render in software and the
  load varies with the workload?

## Future Possibilities

These are not part of this proposal.

- **Network-isolated Linux instances**: a rootless Podman pod per instance gives
  each its own network namespace, so drivers keep fixed ports and may create
  their own interfaces.
- **The native flavours over SSH**, for hosts that do accept SSH, once the SSH
  path does slot accounting.
- **A rootless quadlet flavour** for Linux hosts that want containerised
  instances. Its files go under the base directory or
  `~/.config/containers/systemd`, it uses `systemctl --user`, and its commands
  are argv, not shell strings, giving it the confinement the systemd flavour
  already has.
- **A typed instance API** (DD-6, option 3), as an opt-in strict mode in which
  the agent renders and starts instances itself and the cluster sends only
  exporter configs.
- **ServiceAccount-bound dial authorization** (DD-3, option 2), or workload
  identity as JEP-0018 proposes, replacing the dial credential.
- **Agent self-update**, so that operators need not log in to each host to
  upgrade.
- **Placement across hosts.** An `ExporterSet` could name a `HostAgent` label
  selector instead of one host and let the provisioner choose by free
  capacity.
- **The same transport for other off-cluster provisioners**, for example
  vendor emulators on bare metal.

## Implementation History

- 2026-12-01: JEP drafted, with a reference implementation in four stacked
  changes following the Implementation Plan.

## Implementation Plan

1. `jumpstarter-exec connect`, with the `HostAgentService` proto, generated
   Go and Python code, the NDJSON file operations and the host policy.
2. The `HostAgent` CRD, credential minting, `HostAgentService` in the
   controller, and operator RBAC.
3. `AgentHost`, `transport: agent`, capacity and slots in the provisioner.
4. The native deployment flavours: launchd, then systemd.

## References

- [JEP-0014: Virtual Scalable Exporters](JEP-0014-virtual-scalable-exporters.md),
  *External and Off-Cluster Provisioning*
- `controller/internal/exporterset/provisioners/qemu-ssh/`: the provisioner
  and `RemoteHost`
- `rust/jumpstarter-exec/`: `serve` and its NDJSON protocol
- `protocol/proto/jumpstarter/v1/router.proto`: the router stream
- JEP-0018 (proposed): mTLS workload identity, a possible successor to the dial
  credential (DD-3)
- `launchctl(1)` and `launchd.plist(5)` (macOS manual pages)
- `systemctl(1)`, `systemd.service(5)` and `loginctl(1)` (systemd manual pages)

---

*This JEP is licensed under the
[Apache License, Version 2.0](https://www.apache.org/licenses/LICENSE-2.0),
consistent with the Jumpstarter project.*
