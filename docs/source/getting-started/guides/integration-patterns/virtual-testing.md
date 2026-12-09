# Virtual Testing

The `kubevirt.jumpstarter.dev` {term}`provisioner` creates virtual machines on a remote
[KubeVirt](https://kubevirt.io/) / [OpenShift Virtualization](https://docs.openshift.com/container-platform/latest/virt/about_virt/about-virt.html)
cluster and manages them through the Jumpstarter {term}`ExporterSet` lifecycle.

This guide walks through configuring a two-cluster setup where:

- A **management cluster** (e.g. kind) runs the Jumpstarter {term}`operator` and
  lightweight {term}`exporter` pods.
- A **target cluster** (e.g. OpenShift with CNV) runs the actual VMs.

## Prerequisites

- Jumpstarter operator installed on the management cluster, with
  `kubevirt.jumpstarter.dev` enabled in the Jumpstarter {term}`CR`'s
  `spec.exporterSets.provisioners` list
- A KubeVirt-capable target cluster (OpenShift Virtualization or upstream
  KubeVirt)
- A kubeconfig for the target cluster with permissions to get, create, and
  delete `VirtualMachine` and `Service` resources, to list
  `VirtualMachineInstance` resources, and to get and create `DataVolume`
  resources; `NodePort` access also needs cluster-scoped `list` on Nodes
- The exporter image available to the management cluster:
  `quay.io/jumpstarter-dev/jumpstarter` by default, which includes the KubeVirt
  {term}`driver`s. Override it with `images.exporter` in the {term}`VirtualTargetClass` or
  ExporterSet.

For flashing, CDI must be installed and its HTTPS upload proxy must be reachable
from the exporter pod on the management cluster. Configure `storage.uploadProxyURL`
with the proxy's base URL. Use `storage.uploadProxyCA` for a PEM CA bundle when the
proxy certificate is not signed by a publicly trusted CA.

The target kubeconfig also needs `get` and `patch` on VirtualMachines, `get` and
`list` on VirtualMachineInstances, `get` on PVCs, `get`, `create`, and `delete`
on DataVolumes, and `create` on `uploadtokenrequests.upload.cdi.kubevirt.io` in
the VM namespace.
It needs cluster-scoped `get` on the StorageClasses used by the disks.

Flashing currently requires an `Immediate` storage class with storage accessible
to the VM. `WaitForFirstConsumer` is rejected before allocating replacement disks;
the driver does not force binding. Allow quota for both the current and replacement
disks, and for CDI scratch space during conversion.

## Architecture

```text
+--------------------------+       +------------------------------+
|   Management Cluster     |       |   Target Cluster (CNV)       |
|                          |       |                              |
|  ExporterSet controller  |------>|  VirtualMachine CR           |
|  Exporter Pod            |       |  DataVolume (disk image)     |
|    +- KubevirtPower      |------>|  SSH Service (NodePort/LB)   |
|    +- KubevirtConsole    |       |  Forward Port Services       |
|    +- KubevirtStorage    |       |                              |
|    +- ssh (TcpNetwork)   |       |                              |
|    +- custom (TcpNetwork)|       |                              |
+--------------------------+       +------------------------------+
```

The provisioner creates VMs with `RunStrategy: Halted` - the Python
`KubevirtPower` driver's `power.on()` starts the VM.

## Setup

### 1. Create a credentials Secret

The provisioner needs a kubeconfig to reach the target cluster. Create a Secret
in the management cluster's namespace:

```bash
kubectl create secret generic kubevirt-credentials \
  --from-file=kubeconfig=/path/to/target-kubeconfig \
  -n jumpstarter-lab
```

### 2. Create a VirtualTargetClass

The VirtualTargetClass defines the provisioner backend and shared
parameters for all VMs in the pool.

#### Minimal example (containerDisk)

```yaml
apiVersion: virtualtarget.jumpstarter.dev/v1alpha1
kind: VirtualTargetClass
metadata:
  name: kubevirt-basic
  namespace: jumpstarter-lab
spec:
  provisioner: kubevirt.jumpstarter.dev
  bindingMode: Immediate
  reclaimPolicy: Delete
  credentialsSecretRef:
    name: kubevirt-credentials
  parameters:
    namespace: my-vms
    image: quay.io/containerdisks/fedora:latest
```

#### Full example (DataVolume + SSH + port forwarding + cloud-init)

```yaml
apiVersion: virtualtarget.jumpstarter.dev/v1alpha1
kind: VirtualTargetClass
metadata:
  name: kubevirt-full
  namespace: jumpstarter-lab
spec:
  provisioner: kubevirt.jumpstarter.dev
  bindingMode: Immediate
  reclaimPolicy: Delete
  credentialsSecretRef:
    name: kubevirt-credentials
  parameters:
    namespace: my-vms
    resources:
      cpu: 4
      memory: "8Gi"
      storage: "40Gi"
    sshAccess: LoadBalancer
    forwardPorts:
      adb: 6520
      web: 8080
    cloudInit: |
      #cloud-config
      ssh_pwauth: false
      ssh_authorized_keys:
        - "ssh-ed25519 REPLACE_WITH_YOUR_PUBLIC_KEY"
      runcmd:
        - apt-get update
        - apt-get install -y docker.io
    storage:
      type: dataVolume
      uploadProxyURL: "https://cdi-uploadproxy.apps.example.com"
      size: "40Gi"
      source:
        http:
          url: "https://cloud-images.ubuntu.com/releases/24.04/release/ubuntu-24.04-server-cloudimg-amd64.img"
```

### 3. Create an ExporterSet

The ExporterSet references the VirtualTargetClass and defines how many
replicas (VMs) to maintain:

```yaml
apiVersion: virtualtarget.jumpstarter.dev/v1alpha1
kind: ExporterSet
metadata:
  name: kubevirt-pool
  namespace: jumpstarter-lab
spec:
  minReplicas: 1
  maxReplicas: 3
  selector:
    matchLabels:
      app: kubevirt-pool
  template:
    metadata:
      labels:
        app: kubevirt-pool
    spec:
      drivers: []
  virtualTargetClassName: kubevirt-full
```

## Parameter Reference

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `namespace` | string | *required* | Namespace on the target cluster for VMs |
| `image` | string | *required for containerDisk* | Container disk image |
| `architecture` | string | KubeVirt cluster default (`arm64` with `abootqemukvm`) | VM architecture (`amd64` or `arm64`). The machine type is the target cluster's default for it. |
| `uefi` | bool | `false` | Boot with EFI firmware (Secure Boot disabled); cannot be combined with `abootqemukvm` |
| `abootqemukvm` | bool | `false` | Enable the KubeVirt U-Boot plugin for this `VirtualTargetClass` |
| `resources.cpu` | int | `2` (`4` with `abootqemukvm`) | vCPU cores |
| `resources.memory` | string | `"4Gi"` | Guest memory (minimum `"4Gi"` with `abootqemukvm`) |
| `resources.storage` | string | `"20Gi"` | Default disk size when `storage.size` is not set |
| `sshAccess` | string | `""` | `"NodePort"` or `"LoadBalancer"` to expose SSH |
| `forwardPorts` | map | `{}` | Named ports to forward (e.g. `adb: 6520`) |
| `cloudInit` | string | `""` | Cloud-init userdata |
| `storage.type` | string | `"containerDisk"` | `"containerDisk"` or `"dataVolume"` |
| `storage.size` | string | `resources.storage` | DataVolume disk size |
| `storage.storageClassName` | string | `""` | Storage class for the DataVolume |
| `storage.accessModes` | list | `["ReadWriteOnce"]` | PV access modes |
| `storage.volumeMode` | string | StorageProfile default | `Block` or `Filesystem` |
| `storage.uploadProxyURL` | string | | HTTPS CDI upload proxy base URL; required for flashing |
| `storage.uploadProxyCA` | string | System trust store | PEM CA bundle for the upload proxy |
| `storage.disks` | map | Single `root` disk | Named disk definitions; requires `dataVolume` storage and a `root` entry |
| `storage.disks.<name>.size` | string | `storage.size` | Disk capacity, including the expanded size of an uploaded image |
| `storage.disks.<name>.bootOrder` | integer | `1` for `root` | Positive, unique boot priority |
| `storage.disks.<name>.source` | object | `{blank: {}}` | Initial image: HTTP, registry, cloned PVC, or blank disk |
| `storage.source.http.url` | string | | HTTP URL for disk image |
| `storage.source.registry.image` | string | | Container registry image |
| `storage.source.pvc.name` | string | | Clone from existing PVC |
| `storage.source.pvc.namespace` | string | | PVC namespace |

Named disks inherit `size`, `storageClassName`, `accessModes`, and `volumeMode`
from `storage`; each disk may override these settings. Without `storage.disks`,
the existing `storage.size` and `storage.source` settings describe `root`.
An omitted source creates a blank disk. With named disks, put the root source
under `storage.disks.root.source` instead of `storage.source`.

For example, a boot disk and a separate data disk:

```yaml
storage:
  type: dataVolume
  storageClassName: vm-disks
  uploadProxyURL: "https://cdi-uploadproxy.apps.example.com"
  disks:
    root:
      size: "30Gi"
      source:
        registry:
          image: quay.io/containerdisks/fedora:latest
    data:
      size: "50Gi"
      source:
        blank: {}
```

Disks have stable names and serial numbers and use the virtio bus. Names must be
DNS-1123 labels of at most 20 characters, and `cloudinit` is reserved. The
provisioner creates standalone DataVolumes owned by the remote VM;
source PVCs are cloned, and are not adopted or deleted.
Initial and flashed DataVolumes keep VM owner references for garbage collection
without blocking VM deletion. Creating them does not require permission to update
`virtualmachines/finalizers`.

### UEFI and ARM64 `abootqemukvm` (U-Boot)

Set `uefi: true` to configure an EFI bootloader with Secure Boot disabled.
Set `architecture: arm64` alongside it for an AArch64 guest, or use
`architecture: amd64` for an x86-64 guest. Omitting `architecture` leaves
architecture selection to KubeVirt.

For ARM64 `abootqemukvm` images, set `abootqemukvm: true` on the
`VirtualTargetClass`. This selects the U-Boot plugin and requires
`architecture: arm64` (inferred if omitted). The plugin needs the target
cluster's Arm64 machine type to be `virt` or a versioned `virt-*` type, as
KubeVirt's default is. The provisioner defaults to 4 vCPUs and requires at least
`4Gi` of memory.

On the target cluster, an administrator enables the KubeVirt `Plugins` feature
gate and installs the Plugin and its admission policy. The manifests are in
`controller/internal/exporterset/provisioners/kubevirt/aboot-hook`. Apply
`plugin-v1.9.yaml` when the Plugin API exposes `spec.domainHooks`, or
`plugin-v1.10.yaml` when it exposes `spec.launcherHooks`. Both use
`plugin.kubevirt.io/v1alpha1`. The admission policy requires
`admissionregistration.k8s.io/v1` support for `MutatingAdmissionPolicy`.

From the Jumpstarter checkout, run the following against the target cluster.
This example uses the v1.9 schema.

```bash
plugin_dir=controller/internal/exporterset/provisioners/kubevirt/aboot-hook
kubectl apply -f "$plugin_dir/plugin-v1.9.yaml" -f "$plugin_dir/admission.yaml"
kubectl label namespace <target-namespace> jumpstarter.dev/abootqemukvm=true
```

The admission policy supplies the plugin image to opted-in launcher pods, with
CPU and memory requests equal to its limits. A namespace ResourceQuota on limits
then admits the pod, and VMIs with dedicated CPUs keep the Guaranteed QoS class.
To use a custom image, change the image in `admission.yaml`. The supplied
Containerfile builds the plugin and gets the firmware from the CentOS
Automotive SIG `autosig-u-boot` package. Replace any
`abootqemukvmHookImage` setting with `abootqemukvm: true`.

## Auto-Injected Drivers

The provisioner automatically injects the following drivers into the exporter
config:

| Driver | Type | Purpose |
|--------|------|---------|
| `power` | `KubevirtPower` | Start/stop/read via KubeVirt API |
| `console` | `KubevirtConsole` | Serial console via WebSocket |
| `storage` | `KubevirtStorage` | Flash disk images via DataVolume (`dataVolume` storage only) |
| `ssh` | `TcpNetwork` | SSH connectivity (when `sshAccess` is set) |
| *port name* | `TcpNetwork` | One per `forwardPorts` entry, named after it (for example `adb`) |

All KubeVirt drivers receive the remote cluster's kubeconfig automatically.

## Usage

### Leasing an exporter

```bash
jmp shell -l app=kubevirt-pool
```

### Power management

```bash
j power on
j power read    # voltage=5.0 V while the VM runs, 0.0 V otherwise
j power off
```

### Serial console

```bash
j console pipe
```

### SSH (when sshAccess is configured)

The `ssh` TcpNetwork driver provides raw TCP access to port 22. Use it with
`PexpectAdapter` or connect directly via the resolved Service address.

### Storage flashing

Replace the VM's root disk with a new image:

```bash
j storage flash /path/to/new-image.qcow2
j power on
```

Flash a named data disk, or replace several disks together:

```bash
j storage flash --target data:/path/to/dataset.raw
j storage flash --target root:/path/to/os.qcow2 --target data:/path/to/dataset.raw
```

A positional file always targets `root`. Targets are whole disks, not partitions.
Unspecified disks keep their contents. Files and HTTP(S) URLs use the standard
Jumpstarter resource transfer path; the exporter streams them to CDI without
storing a full image locally. CDI supports raw and qcow2 images, including its
supported compressed image formats. `containerDisk` volumes cannot be flashed;
use `storage.type: dataVolume`; with `containerDisk` storage the storage driver is
not injected at all.

The command creates every replacement DataVolume and its upload pod up front, so a
missing quota or an unusable storage class fails before anything is uploaded. A
volume that CDI reports as over the namespace quota fails once that has persisted
for about a minute, since the pressure can be transient, and one that is still
provisioning fails after `provision_timeout` (five minutes by default); either way
the error carries CDI's conditions, including the quota message, well before the
flash timeout. It then uploads
each disk and waits for CDI processing to finish. Once every upload succeeds, it stops
the VM, waits for the VMI to disappear, and switches all selected disk references in
one conditional update. A successful flash leaves the VM off. It does not verify that
the new OS boots. Disk contents persist across power cycles and exporter restarts and
follow the VM's reclaim policy.

An upload or conversion failure preserves the current disks and leaves a running
VM running. CDI restarts the upload pod when conversion or resizing fails after the
transfer, so a restart of that pod fails the flash with the DataVolume's conditions
instead of waiting for the timeout. A shutdown failure also preserves the current
disks: activation waits out the VM's termination grace period, never less than
`shutdown_timeout`, and if the wait still times out the uploaded images are
discarded; the VM may remain off. Power requests wait while the driver stops the VM
and swaps the disk references, but a flash that is still uploading does not block
power. A flash whose setup fails or is interrupted discards its own volumes, so
re-running the flash is the retry.

An interrupted flash needs no manual recovery: the next flash, or the next
{term}`lease`, cleans it up. The next flash discards uncommitted replacement volumes,
and if activation already succeeded it preserves the new disks and finishes
cleaning up the old ones. A second flash started while the first is unfinished
preempts it, releasing the volumes and claims the first one staged before creating
its own: the preempted operation's calls fail as no longer active. Cleanup
failure does not roll back an activated image. The operation record is stored
on the VM, so cleanup does not depend on the exporter pod's filesystem. A
subsequent flash gets a new operation ID and fresh volumes; interrupted uploads
are not resumed. Run one exporter per VM: two exporters pointing at the same VM
are not supported, and their power and flash operations can interleave.

## Lifecycle

- **Create**: ExporterSet controller -> provisioner creates VM + Services on
  target cluster -> exporter pod starts on management cluster
- **Running**: Exporter pod uses kubeconfig to control VM via KubeVirt API
- **Delete**: `reclaimPolicy: Delete` -> provisioner deletes VM and Services on
  target cluster. Services also have `ownerReferences` to the VM as a
  secondary cleanup mechanism.

`ExitAndReplace` currently restarts the KubeVirt exporter inside the same pod
when a lease ends. The VM and its disk contents persist because the exporter
runs as a restarting sidecar and the pod never reaches a terminal phase.
Lease release therefore does not currently provide a fresh VM or reset its disks.

## Networking

### SSH Access

When `sshAccess` is set to `NodePort` or `LoadBalancer`, the provisioner:

1. Adds port 22 to the VMI interface
2. Creates a Service on the target cluster selecting the VM's pod
3. Waits for a reachable Service address (LoadBalancer ingress or a cluster
   node address for NodePort) and injects a `TcpNetwork` driver with the
   resolved host and port

### Port Forwarding

Each entry in `forwardPorts` follows the same pattern - a port is added to the
VMI interface, a Service is created, and a `TcpNetwork` driver is injected with
the resolved address. The Service is a `LoadBalancer` when `sshAccess` is
`LoadBalancer`, and a `NodePort` otherwise.

## Troubleshooting

### VM not starting

Check the VirtualMachine status on the target cluster:

```bash
oc get vm -n <namespace>
oc describe vm <vm-name> -n <namespace>
```

### DataVolume stuck importing

Check the DataVolume and CDI importer pod:

```bash
oc get dv -n <namespace>
oc get pods -n <namespace> | grep importer
```

### Exporter pod not connecting

Verify the credentials Secret contains a valid kubeconfig:

```bash
kubectl get secret kubevirt-credentials -n jumpstarter-lab -o jsonpath='{.data.kubeconfig}' | base64 -d | head -5
```

### Service not reachable

Check the Service and endpoints on the target cluster:

```bash
oc get svc -l jumpstarter.dev/provisioner=kubevirt.jumpstarter.dev -n <namespace>
oc get endpoints <svc-name> -n <namespace>
```
